"""Serve the optional local workbench on the loopback interface."""

from __future__ import annotations

import argparse
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    from ...workbench import Workbench
    from ...workbench.server import serve

    return serve(Workbench(args.root, spec=args.spec), args.port)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "workbench", help="Edit, inspect and compile a workspace in a local browser page",
        description="Serve the local workbench on 127.0.0.1. See docs/local-workbench.md.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Workspace root (default: current directory)")
    parser.add_argument("--spec", default=None, help="Workspace-relative pipeline spec (default: discovered in the root)")
    parser.add_argument("--port", type=int, default=0, help="Loopback port; 0 selects a free one (default)")
    parser.set_defaults(handler=run)
