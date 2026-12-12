"""``docforge obligations plan|run|gate|status``: audit obligations from the command line.

The existing ``docforge audit PATH`` command audits a DOCX package; this
command works on a ``docforge.audit.policy.v1`` policy.  Logic lives in
``docforge.obligations``.  ``run`` executes only the built-in checks:
consumer validators are registered from Python, so a policy that names one
reports it ``unavailable`` here.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("obligations", help="Plan, run and gate audit obligations of a policy")
    actions = parser.add_subparsers(dest="obligations_action", required=True)
    for name, help_text in (
        ("plan", "List every unmet requirement and what to do (exit 0)"),
        ("run", "Run the built-in checks, record existing views and write receipts"),
        ("gate", "Evaluate the policy; exit 1 when the gate fails"),
        ("status", "Show the status of every requirement (exit 0)"),
    ):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("--policy", type=Path, required=True, help="Audit policy file (JSON, or YAML with PyYAML)")
        action.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root (default: current directory)")
        action.add_argument("--artifacts", type=Path, required=True, help="Artifact map file (docforge.audit.artifacts.v1)")
        action.add_argument("--receipts", default=None, metavar="DIR", help="Workspace-relative receipts directory (default: audit/receipts)")
        action.add_argument("--scope", default=None, metavar="REF", help="Only obligations whose target is in REF, or obligation:<id>")
        mode = action.add_mutually_exclusive_group()
        mode.add_argument("--strict", dest="mode", action="store_const", const="strict", help="Refuse unmet required obligations (default)")
        mode.add_argument("--draft", dest="mode", action="store_const", const="draft", help="Report unmet obligations as warnings")
        action.add_argument("--json", action="store_true", help="Print JSON")
        action.set_defaults(mode="strict")
    parser.set_defaults(handler=_run)


def _run(args: argparse.Namespace) -> int:
    from ...obligations import (
        DEFAULT_RECEIPTS_DIR,
        CheckRegistry,
        FileEvidenceResolver,
        ReceiptStore,
        evaluate,
        gate_report,
        load_policy,
        plan,
        run_checks,
    )

    policy = load_policy(args.policy)
    resolver = FileEvidenceResolver.from_file(args.workspace, args.artifacts)
    store = ReceiptStore(args.workspace, args.receipts or DEFAULT_RECEIPTS_DIR)
    only = policy.select(args.scope) if args.scope else None
    # A fresh registry holds only the built-in checks: the CLI never runs consumer code.
    registry = CheckRegistry()

    if args.obligations_action == "run":
        outcomes = run_checks(policy, resolver, store=store, only=only, registry=registry)
        if args.json:
            print(json.dumps([item.to_dict() for item in outcomes], ensure_ascii=False, indent=2))
        else:
            for item in outcomes:
                print(f"{item.outcome:13} {item.obligation} #{item.requirement} {item.kind}: {item.message}")
        return 0 if all(item.outcome in ("pass", "fail") for item in outcomes) else 1

    state = evaluate(policy, resolver, store, registry=registry, only=only)
    if args.obligations_action == "plan":
        result = plan(policy, state)
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2) if args.json else result.to_text(), end="" if not args.json else "\n")
        return 0
    if args.obligations_action == "status":
        if args.json:
            print(json.dumps(state.to_dict(), ensure_ascii=False, indent=2))
        else:
            for item in state.requirements():
                print(f"{item.status:13} [{item.severity}] {item.obligation} #{item.index} {item.kind} on {item.target}: {item.message}")
        return 0
    report = gate_report(policy, state, mode=args.mode)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"audit gate ({args.mode}): {report.status}")
        for diagnostic in report.diagnostics:
            print(f"- {diagnostic.severity} {diagnostic.code}: {diagnostic.message}")
    return 1 if report.status == "fail" else 0
