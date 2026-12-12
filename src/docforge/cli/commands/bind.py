"""Read and verify scientific bindings in native Markdown or LaTeX source."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("bind", help="Resolve and check explicit manuscript data bindings")
    parser.add_argument("source", type=Path)
    parser.add_argument("--document-id", required=True, help="Stable logical id of this source")
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--registry", default="docforge.data.json", help="Workspace-relative data registry")
    parser.add_argument("--lock", default="docforge.data.lock.json", help="Workspace-relative accepted data lock")
    parser.add_argument("--required", action="append", default=[], metavar="OCCURRENCE")
    parser.add_argument("--exemption", action="append", default=[], metavar="RECEIPT", help="Workspace-relative receipt")
    parser.add_argument("--allow", action="append", default=[], metavar="DATA_REF", help="Restrict publication to these refs")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--strict", action="store_true", dest="strict", default=True)
    mode.add_argument("--draft", action="store_false", dest="strict")
    parser.add_argument("-o", "--output", type=Path, help="Write staged native source and its SHA-256 sidecar")
    parser.add_argument("--usage", type=Path, help="Write a docforge.usage.v1 record")
    parser.add_argument("--force", action="store_true", help="Replace existing outputs after verification")
    parser.add_argument("--json", action="store_true", help="Print diagnostics and per-occurrence inspection data as JSON")
    parser.set_defaults(handler=_run)


def _run(args: argparse.Namespace) -> int:
    from ...bindings import read_bound_source, write_binding_outputs
    from ...contracts import ResourceRef, read_receipt
    from ...data import DataResolver, load_lock, load_registry

    allowed = tuple(ResourceRef.parse(text) for text in args.allow)
    if any(ref.kind != "data" or ref.part for ref in allowed):
        raise ValueError("--allow entries must be data references")

    def authorize(ref: ResourceRef) -> bool:
        return any(
            choice.id == ref.id and ref.kind == "data"
            and (not choice.version or not ref.version or choice.version == ref.version)
            and (not choice.selector or choice.selector == ref.selector)
            for choice in allowed
        )

    registry = load_registry(args.workspace, args.registry)
    lock = load_lock(args.workspace, args.lock)
    resolver = DataResolver(args.workspace, registry, lock, mode="pinned" if args.strict else "draft")
    exemptions = tuple(read_receipt(args.workspace, path) for path in args.exemption)
    result = read_bound_source(
        args.source, document_id=args.document_id, resolver=resolver, strict=args.strict,
        required=args.required, exemptions=exemptions, authorize=authorize if allowed else None,
    )
    if result.ok and (args.output is not None or args.usage is not None):
        write_binding_outputs(result, source=args.source, output=args.output, usage=args.usage, force=args.force)
    if args.json:
        print(json.dumps({
            "ok": result.ok, "source_revision": result.source_revision,
            "occurrences": [item.to_dict() for item in result.occurrences],
            "diagnostics": [item.to_dict() for item in result.diagnostics],
            "inspection": result.inspection, "usage": list(result.usage),
        }, ensure_ascii=False, indent=2))
    else:
        for item in result.occurrences:
            print(f"{item.occurrence} [{item.state}] {item.display}")
        for diagnostic in result.diagnostics:
            print(f"{diagnostic.severity} [{diagnostic.code}] {diagnostic.message}")
    return 0 if result.ok else 1
