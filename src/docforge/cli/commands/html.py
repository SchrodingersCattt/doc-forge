"""``docforge html``: project a Markdown or LaTeX source to a static inspection page, or check a page."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "html",
        help="Project Markdown/LaTeX to a static inspection HTML page, or check a page (docforge.html.v1)",
        description=(
            "Render SOURCE (Markdown or LaTeX) as one offline HTML page with a .sha256 sidecar, "
            "or with --check, check the HTML page SOURCE against the docforge.html.v1 contract. "
            "Exit 0 ok, 1 refused render or failed check, 2 usage or input error."
        ),
    )
    parser.add_argument("source", type=Path, help="Markdown or LaTeX source; with --check, the HTML page to check")
    parser.add_argument("-o", "--output", type=Path, help="Output .html path (its .sha256 sidecar is written beside it)")
    parser.add_argument("--document-id", help="Logical document id (default: derived from the source file name)")
    parser.add_argument("--title", help="Page title (default: the document title)")
    parser.add_argument("--force", action="store_true", help="Replace an existing page and sidecar")
    parser.add_argument("--check", action="store_true", help="Check SOURCE as a generated page; writes nothing")
    parser.set_defaults(handler=run)


def _print_diagnostics(diagnostics) -> None:
    for item in diagnostics:
        print(f"{item.severity} [{item.code}]: {item.message}", file=sys.stderr)


def run(args: argparse.Namespace) -> int:
    if args.check:
        extra = [flag for flag, value in (("--output", args.output), ("--document-id", args.document_id),
                                          ("--title", args.title), ("--force", args.force)) if value]
        if extra:
            print(f"error: --check takes only the page to check, not {', '.join(extra)}", file=sys.stderr)
            return 2
        from ...html import check_html_contract

        if not args.source.is_file():
            raise FileNotFoundError(f"page not found: {args.source}")
        report = check_html_contract(args.source)
        _print_diagnostics(report.diagnostics)
        states = report.metrics.get("states", {})
        counts = ", ".join(f"{count} {state}" for state, count in states.items())
        print(f"{report.status}: {args.source.name}" + (f" (handles: {counts})" if counts else ""))
        return 0 if report.ok else 1
    if args.output is None:
        print("error: -o/--output is required unless --check is given", file=sys.stderr)
        return 2
    from ...html import render_source, write_html
    from ...publish import VerificationError

    result = render_source(args.source, document_id=args.document_id, title=args.title)
    try:
        written = write_html(result, args.output, force=args.force)
    except VerificationError as error:
        # A refused render reports the render's findings; a failed check reports the check's.
        _print_diagnostics(result.diagnostics if error.report is None else error.diagnostics)
        print(f"error: {error}", file=sys.stderr)
        return 1
    _print_diagnostics(result.diagnostics)
    counts = ", ".join(f"{count} {state}" for state, count in result.state_counts().items())
    print(f"wrote {written.output} ({written.digest}; handles: {counts})")
    return 0
