"""``docforge package``: create, verify and open one portable release file."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    from ...package import create_package, open_package, verify_package

    if args.package_command == "create":
        report = create_package(args.release, args.output, workspace=args.workspace, lock=args.lock,
                                receipts=args.receipt, grants=args.grant, force=args.force)
    elif args.package_command == "verify":
        report = verify_package(args.package, expected=args.digest)
    else:
        report = open_package(args.package, args.output, expected=args.digest)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("package", help="Create, verify or open a portable release package")
    parser.set_defaults(handler=run)
    commands = parser.add_subparsers(dest="package_command", required=True)
    create = commands.add_parser("create", help="Package an existing published release directory")
    create.add_argument("release", type=Path, help="Published directory, such as dist")
    create.add_argument("-o", "--output", type=Path, required=True)
    create.add_argument("--workspace", type=Path, help="Root for the lock and receipts (default: the release's parent)")
    create.add_argument("--lock", help="Workspace-relative data lock (default: docforge.data.lock.json when present)")
    create.add_argument("--receipt", action="append", default=[], help="Workspace-relative receipt (repeatable)")
    create.add_argument("--grant", action="append", default=[], metavar="DATA_ID",
                        help="Data id the package may name although the released HTML does not expose it (repeatable)")
    create.add_argument("--force", action="store_true")
    for name, text in (("verify", "Check every entry and digest"), ("open", "Verify, then extract to a new directory")):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("package", type=Path)
        sub.add_argument("--digest", help="Package digest received separately from the file (sha256:...)")
        if name == "open":
            sub.add_argument("-o", "--output", type=Path, required=True)
