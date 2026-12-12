"""Open a local project as read-only scientific review HTML."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    from ...compile import load_spec
    from ...workspace import preview

    result = preview(
        args.workspace, load_spec(args.workspace, args.spec), tuple(args.targets), profile=args.profile,
        output_dir=args.output_dir, run_id=args.run_id,
    )
    print(json.dumps({
        "success": result.success, "status": result.pipeline.publication_status,
        "manifest": str(result.manifest) if result.manifest is not None else None,
        "snapshot": result.plan.snapshot.digest,
        "artifacts": [item.to_dict() for item in result.pipeline.artifacts],
    }, ensure_ascii=False))
    if not result.success:
        print(result.pipeline.report, file=sys.stderr, end="")
    return 0 if result.success else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("preview", help="Build a scientific draft as local inspection HTML")
    parser.add_argument("targets", nargs="*", metavar="TARGET")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--profile")
    parser.add_argument("--run-id")
    parser.set_defaults(handler=run)
