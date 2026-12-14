"""``docforge claims``: check, query and list an argument graph.

The module parses arguments and prints results.  The checks, the impact
query and all file handling live in ``docforge.arguments``, which is imported
inside the handlers.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _graph(args: argparse.Namespace):
    from ...arguments import DEFAULT_GRAPH_NAME, load_graph

    return load_graph(args.workspace, args.graph or DEFAULT_GRAPH_NAME)


def _versions(args: argparse.Namespace):
    from ...arguments import load_evidence_versions

    return load_evidence_versions(args.workspace, args.versions) if args.versions else None


def _sources(values: list[str]) -> dict[str, str]:
    sources: dict[str, str] = {}
    for value in values:
        document_id, separator, path = value.partition("=")
        if not separator or not document_id or not path:
            raise ValueError(f"--source expects ID=PATH, got {value!r}")
        if document_id in sources:
            raise ValueError(f"--source names document {document_id!r} twice")
        sources[document_id] = path
    return sources


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _run_check(args: argparse.Namespace) -> int:
    from ...arguments import assess_claims, check_arguments, read_sources

    graph = _graph(args)
    documents = read_sources(args.workspace, _sources(args.source)) if args.source else None
    versions = _versions(args)
    report = check_arguments(
        graph, documents=documents, evidence_versions=versions, receipts_root=args.workspace, strict=args.strict,
    )
    if args.json:
        assessments = assess_claims(graph, evidence_versions=versions, receipts_root=args.workspace)
        payload = report.to_dict()
        payload["strict"] = args.strict
        payload["claims"] = [item.to_dict() for item in assessments.values()]
        _print_json(payload)
    else:
        for item in report.diagnostics:
            print(f"{item.severity} {item.code}: {item.message}")
        errors = sum(1 for item in report.diagnostics if item.severity == "error")
        warnings = sum(1 for item in report.diagnostics if item.severity == "warning")
        print(
            f"{len(graph.claims)} claim(s), {len(graph.relations)} relation(s): {report.status} "
            f"({errors} error(s), {warnings} warning(s))"
        )
    return 1 if report.status == "fail" else 0


def _run_impact(args: argparse.Namespace) -> int:
    from ...arguments import claims_affected_by

    affected = claims_affected_by(_graph(args), args.refs)
    if args.json:
        _print_json({"refs": args.refs, "affected": [item.to_dict() for item in affected]})
        return 0
    if not affected:
        print("no claim rests on the given reference(s)")
    for item in affected:
        print(f"claim {item.claim}: candidate for reassessment")
        for step in item.path:
            print(f"  {step.describe()}")
    return 0


def _run_list(args: argparse.Namespace) -> int:
    from ...arguments import assess_claims

    graph = _graph(args)
    assessments = assess_claims(graph, evidence_versions=_versions(args), receipts_root=args.workspace)
    if args.json:
        _print_json({"graph": graph.to_dict(), "claims": [item.to_dict() for item in assessments.values()]})
        return 0
    for claim in graph.claims:
        assessment = assessments[claim.id]
        print(f"claim {claim.id} [{claim.kind}] {claim.statement}")
        if claim.scope:
            print(f"  scope: {claim.scope}")
        for anchor in claim.anchors:
            print(f"  anchor: document {anchor.document}, {anchor.target}")
        for item in assessment.evidence:
            print(f"  evidence: {item.role} {item.ref} ({item.state})")
        for issue in assessment.upstream:
            print(f"  rests on {issue.describe()}")
        review = assessment.review
        by = f", {review.verdict} by {review.actor_type} {review.actor_id}" if review.actor_id else ""
        print(f"  review: {review.state}{by}")
    for relation in graph.relations:
        source = relation.source or json.dumps(relation.text)
        print(f"relation {relation.id}: {source} -[{relation.type}]-> {relation.target}")
    return 0


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workspace", type=Path, default=Path("."),
        help="Directory that every other path is relative to and confined in (default: current directory)",
    )
    parser.add_argument("--graph", default=None, help="Argument graph file (default: docforge.arguments.json)")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of text")


def register(subparsers) -> None:
    parser = subparsers.add_parser("claims", help="Check, query and list explicit claims, evidence and relations")
    parser.set_defaults(handler=lambda args: parser.error("choose one of: check, impact, list"))
    commands = parser.add_subparsers(dest="claims_command", required=True)

    check = commands.add_parser(
        "check", help="Check anchors, evidence freshness and review freshness; exit 1 when an error is found",
    )
    _add_common(check)
    check.add_argument(
        "--source", action="append", default=[], metavar="ID=PATH",
        help="Markdown or TeX source of document ID, used to resolve anchors (repeatable)",
    )
    check.add_argument("--versions", default=None, metavar="FILE", help="JSON object: reference text -> current version digest")
    check.add_argument("--strict", action="store_true", help="Treat everything that could not be confirmed as an error")
    check.set_defaults(handler=_run_check)

    impact = commands.add_parser("impact", help="List the claims that rest on the given references")
    _add_common(impact)
    impact.add_argument("refs", nargs="+", metavar="REF", help="Resource reference, for example data:result.metric")
    impact.set_defaults(handler=_run_impact)

    listing = commands.add_parser("list", help="List claims with their evidence and review state, and relations")
    _add_common(listing)
    listing.add_argument("--versions", default=None, metavar="FILE", help="JSON object: reference text -> current version digest")
    listing.set_defaults(handler=_run_list)
