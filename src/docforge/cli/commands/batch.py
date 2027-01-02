"""``docforge batch``: export many figures and compile many targets in one call."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    from ...batch import load_batch, run_batch

    result = run_batch(args.workspace, load_batch(args.workspace, args.batch), spec=args.spec, registry=args.registry,
                       lock=args.lock, workers=args.jobs, strict=args.strict)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.success else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("batch", help="Export many figures and compile many targets in one call")
    parser.add_argument("batch", help="Workspace-relative docforge.batch.v1 JSON file")
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--spec", type=Path, help="Pipeline spec for compile jobs")
    parser.add_argument("--registry", default="docforge.data.json")
    parser.add_argument("--lock", default="docforge.data.lock.json")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="Figure exports to run at the same time (1 to 16)")
    parser.add_argument("--strict", action="store_true", help="Treat every compile warning as a failure")
    parser.set_defaults(handler=run)
