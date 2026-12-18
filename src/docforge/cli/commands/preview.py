"""Open a local project as read-only scientific review HTML."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    if args.draft_dir:
        from ...html.local import run_preview

        if args.targets or args.spec or args.output_dir or args.profile or args.run_id:
            raise ValueError(
                "Use --config or --export with --draft-dir, without workspace targets"
            )
        return run_preview(args)
    if args.export or args.config or args.provider or args.watch or args.port != 8765:
        raise ValueError("Workbench options require --draft-dir")
    from ...compile import load_spec
    from ...workspace import preview

    result = preview(
        args.workspace,
        load_spec(args.workspace, args.spec),
        tuple(args.targets),
        profile=args.profile,
        output_dir=args.output_dir,
        run_id=args.run_id,
    )
    print(
        json.dumps(
            {
                "success": result.success,
                "status": result.pipeline.publication_status,
                "manifest": str(result.manifest)
                if result.manifest is not None
                else None,
                "snapshot": result.plan.snapshot.digest,
                "artifacts": [item.to_dict() for item in result.pipeline.artifacts],
            },
            ensure_ascii=False,
        )
    )
    if not result.success:
        print(result.pipeline.report, file=sys.stderr, end="")
    return 0 if result.success else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "preview", help="Build a scientific draft as local inspection HTML"
    )
    parser.add_argument("targets", nargs="*", metavar="TARGET")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--profile")
    parser.add_argument("--run-id")
    parser.add_argument(
        "--draft-dir",
        type=Path,
        help="Compile a Markdown directory and serve it locally",
    )
    parser.add_argument(
        "--config", type=Path, help="JSON or YAML manuscript configuration"
    )
    parser.add_argument("--provider", help="Installed docforge.preview provider name")
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Loopback port, or 0 to select automatically",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Rebuild on source changes and refresh the reader",
    )
    parser.add_argument(
        "--export",
        type=Path,
        help="Write the offline reader to a new directory and exit",
    )
    parser.set_defaults(handler=run)
