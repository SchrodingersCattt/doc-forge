"""CLI for saved, independently exportable figures."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("figure", help="inspect and export a saved figure")
    parser.set_defaults(handler=run)
    commands = parser.add_subparsers(dest="figure_command", required=True)
    for name, help_text in (("export", "write a figure and its audit sidecars"), ("inspect", "print version, input pins and usage"),
                            ("pack", "write a directory that renders without raw data or analysis code")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("figure", help="figure id under figures/, or workspace-relative JSON declaration")
        sub.add_argument("--workspace", default=".", type=Path)
        sub.add_argument("--registry", default="docforge.data.json")
        sub.add_argument("--lock", default="docforge.data.lock.json")
        if name == "export":
            sub.add_argument("-o", "--output", type=Path, required=True)
            sub.add_argument("--format", choices=("html", "png", "svg", "pdf"))
            sub.add_argument("--force", action="store_true")
        if name == "pack":
            sub.add_argument("-o", "--output", type=Path, required=True, help="new directory")
        sub.set_defaults(handler=run)


def run(args: argparse.Namespace) -> int:
    from ...contracts import validate_id
    from ...figures import load_figure, pack_figure, render_figure, resolve_figure, write_figure
    from ...pipeline.models import confined_path
    from ...publish import VerificationError

    try:
        source = args.figure if args.figure.lower().endswith(".json") else f"figures/{validate_id(args.figure)}.json"
        spec = load_figure(confined_path(args.workspace, source, allow_missing=False))
        if args.figure_command == "pack":
            packed = pack_figure(spec, workspace=args.workspace, output=args.output, lock=args.lock, registry=args.registry)
            print(json.dumps({"figure": spec.id, "output": packed.name}, ensure_ascii=False, indent=2))
            return 0
        figure = resolve_figure(spec, workspace=args.workspace, lock=args.lock, registry=args.registry)
        result = {"figure": str(figure.ref), "pins": [pin.to_dict() for pin in figure.pins]}
        if args.figure_command == "export":
            format = args.format or args.output.suffix.lower().removeprefix(".")
            format = "html" if format == "htm" else format
            written = write_figure(render_figure(figure, format=format), args.output, force=args.force)
            result.update(output=written.output.name, digest=written.digest, receipt=written.receipt.name,
                          usage=written.usage.name)
        else:
            result.update(usage=figure.usage.to_dict())
    except VerificationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
