"""``docforge compile``: plan and run a compile request from the command line.

The command only turns its arguments into a ``BuildRequest`` and calls
``docforge.compile``; planning and building live there.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _set_value(text: str) -> tuple[str, object]:
    """Split ``KEY=VALUE``; the value is JSON when it parses as JSON, else the text itself."""

    key, separator, raw = text.partition("=")
    key = key.strip()
    if not separator or not key:
        raise ValueError(f"--set expects KEY=VALUE, got {text!r}")
    try:
        value: object = json.loads(raw)
    except ValueError:
        value = raw
    return key, value


def _overrides(items: list[str]) -> dict[str, object]:
    overrides: dict[str, object] = {}
    for item in items:
        key, value = _set_value(item)
        if key in overrides:
            raise ValueError(f"--set gives option {key!r} more than once")
        overrides[key] = value
    return overrides


def run(args: argparse.Namespace) -> int:
    from ...compile import BuildRequest, load_spec, plan_build, run_plan

    request = BuildRequest(
        targets=tuple(args.targets),
        profile=args.profile,
        formats=tuple(args.formats) if args.formats else None,
        overrides=_overrides(args.set),
        strict=args.strict,
        publish=not args.no_publish,
    )
    workspace = Path(args.workspace)
    spec = load_spec(workspace, args.spec)
    plan = plan_build(spec, request, workspace=workspace)
    if args.plan:
        print(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2))
        return 0
    result = run_plan(plan, workspace, output_dir=args.output_dir, run_id=args.run_id)
    summary = {
        "success": result.success,
        "publication_status": result.pipeline.publication_status,
        "run_id": result.pipeline.run_id,
        "snapshot": plan.snapshot.digest,
        "manifest": None if result.manifest is None else str(result.manifest),
        "artifacts": [item.to_dict() for item in result.pipeline.artifacts],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not result.success:
        print(result.pipeline.report, file=sys.stderr, end="")
        return 1
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "compile",
        help="Compile documents of a pipeline spec with typed backend configs",
        description=(
            "Plan and build targets (documents of a docforge.pipeline.v1 spec) through the pipeline runner. "
            "See docs/compile.md."
        ),
    )
    parser.add_argument("targets", nargs="*", metavar="TARGET", help="Document ids to build (default: every document)")
    parser.add_argument(
        "--spec", type=Path, default=None,
        help="Pipeline spec (default: the one docforge.pipeline.{json,yaml,yml} in the workspace root)",
    )
    parser.add_argument("--workspace", type=Path, default=Path("."), help="Project root (default: current directory)")
    parser.add_argument(
        "--output-dir", type=Path, default=None, help="Publication directory (default: WORKSPACE/dist)",
    )
    parser.add_argument("--profile", default=None, help="Profile under policy.compile.profiles")
    parser.add_argument(
        "--format", dest="formats", action="append", default=[], metavar="FMT",
        help="Output format to build (repeatable; default: each target's declared outputs)",
    )
    parser.add_argument(
        "--set", action="append", default=[], metavar="KEY=VALUE",
        help="Override a backend option (repeatable); VALUE is parsed as JSON when it parses, else kept as text",
    )
    parser.add_argument("--strict", action="store_true", help="Treat every warning as a failure")
    parser.add_argument("--no-publish", action="store_true", help="Build and verify without replacing the publication")
    parser.add_argument("--plan", action="store_true", help="Print the resolved plan as JSON and build nothing")
    parser.add_argument("--run-id", default=None, help="Run id recorded in the manifest (default: random)")
    parser.set_defaults(handler=run)
