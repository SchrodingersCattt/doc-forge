"""``docforge captions``: resolve structured captions into ordinary Markdown."""

from __future__ import annotations

import argparse
from pathlib import Path


def run(args: argparse.Namespace) -> int:
    from ...captions import resolve_captions

    record = resolve_captions(
        args.inputs, args.captions, numbering_prefix=args.numbering_prefix,
        figures=args.figure, manifest=args.manifest, force=args.force,
    )
    for source in record["sources"]:
        print(source["output"])
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("captions", help="Resolve a structured caption sidecar into plain Markdown")
    parser.add_argument("inputs", nargs="+", type=Path, help="Markdown sources in build order")
    parser.add_argument("--captions", type=Path, required=True, help="docforge.captions.v1 JSON file")
    parser.add_argument("--figure", type=Path, action="append", default=[], help="docforge.figure.v1 JSON used to check panels (repeatable)")
    parser.add_argument("--numbering-prefix", default="", help="Same prefix as the build, e.g. S")
    parser.add_argument("--manifest", type=Path, help="Manifest path (default: beside the first source)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing outputs")
    parser.set_defaults(handler=run)
