"""``docforge data``: status, lock, verify, show, trace and impact of scientific data artifacts.

Thin command: it parses arguments and calls ``docforge.data``.  Exit codes:
0 success; 1 when ``verify`` finds an artifact that is not current, or when
the state of the data refuses the request (stale, unlocked, missing or
corrupt data, a wrong pinned version, a lineage cycle); 2 for usage errors
(bad arguments, reference or selector text, paths, an unreadable registry,
lock or usage file).  A ``DataError`` is printed with its code.
"""

from __future__ import annotations

import argparse
import json
import sys

# Refusals caused by the state of the data rather than by the request: exit 1.
_STATE_CODES = frozenset({
    "data.stale", "data.unlocked", "data.missing", "data.corrupt", "data.receipt_invalid", "data.receipt_mismatch",
    "data.version_mismatch", "data.lock_blocked", "data.lineage_cycle",
})


def _context(args: argparse.Namespace):
    from ...data import load_lock, read_registry

    registry = read_registry(args.workspace, args.registry)
    lock = load_lock(args.workspace, args.lock)
    return registry, lock


def _emit(args: argparse.Namespace, payload: dict, lines: list[str]) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for line in lines:
            print(line)


def _status_lines(report) -> list[str]:
    lines = []
    for item in report.statuses:
        line = f"{item.state:<9} data:{item.id}  {item.path}"
        if item.state != "current":
            line += f"  [{item.code}] {item.message}"
        lines.append(line)
    if not report.conversions_current:
        lines.append("stale     conversions: the declared unit conversions differ from the lock")
    if not report.statuses:
        lines.append("no data artifacts are registered")
    return lines


def _cmd_status(args: argparse.Namespace) -> int:
    from ...data import verify_lock

    registry, lock = _context(args)
    report = verify_lock(args.workspace, registry, lock)
    _emit(args, report.to_dict(), _status_lines(report))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    from ...data import verify_lock

    registry, lock = _context(args)
    report = verify_lock(args.workspace, registry, lock)
    lines = _status_lines(report)
    lines.append("ok: every artifact is current" if report.ok else "not current: accept with 'docforge data lock --accept' after review")
    _emit(args, report.to_dict(), lines)
    return 0 if report.ok else 1


def _cmd_lock(args: argparse.Namespace) -> int:
    from ...data import candidate_lock, diff_lock, write_lock

    registry, lock = _context(args)
    candidate = candidate_lock(args.workspace, registry)
    diff = diff_lock(lock, candidate)
    lines = [f"added    data:{item}" for item in diff.added]
    lines += [f"removed  data:{item}" for item in diff.removed]
    lines += [f"changed  data:{item.id} ({', '.join(item.fields)})" for item in diff.changed]
    if diff.conversions_changed:
        lines.append("changed  conversions")
    if diff.empty:
        lines.append("the lock matches the current data")
    accepted = False
    if args.accept and (not diff.empty or lock is None):
        write_lock(args.workspace, candidate, args.lock)
        accepted = True
        lines.append(f"accepted: wrote {args.lock}")
    elif not diff.empty:
        lines.append("not written: pass --accept to accept this lock")
    payload = {"diff": diff.to_dict(), "accepted": accepted, "lock": args.lock}
    _emit(args, payload, lines)
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    from ...data import DataResolver

    registry, lock = _context(args)
    resolver = DataResolver(args.workspace, registry, lock, mode="draft" if args.draft else "pinned")
    datum = resolver.resolve(args.ref)
    record = datum.to_inspection()
    value = record["value"]
    lines = [
        f"ref       {record['ref']}",
        f"kind      {record['kind']}",
        f"value     {json.dumps(value, ensure_ascii=False)}",
    ]
    if record["unit"]:
        lines.append(f"unit      {record['unit']}")
    if record["uncertainty"] is not None:
        lines.append(f"uncert.   {record['uncertainty']}")
    lines += [
        f"state     {record['state']}",
        f"evidence  {record['evidence']}",
        f"artifact  data:{record['artifact']} ({record['role']}) {record['path']}",
    ]
    if record["receipt"]:
        lines.append(f"operation {record['receipt']['kind']} by {record['receipt']['actor']['id']}")
    for item in record["upstream"]:
        lines.append(f"upstream  {item['role']}: {item['ref']}")
    _emit(args, record, lines)
    return 0


def _cmd_trace(args: argparse.Namespace) -> int:
    from ...data import read_registry, trace

    registry = read_registry(args.workspace, args.registry)
    result = trace(args.workspace, registry, args.ref)
    lines = []
    for hop in result.hops:
        head = f"data:{hop.artifact}  {hop.state}, evidence {hop.evidence}"
        if hop.receipt_kind:
            head += f", {hop.receipt_kind}"
        if hop.outdated:
            head += ", OUTDATED (an input changed since)"
        lines.append(head)
        if hop.note:
            lines.append(f"  {hop.note}")
        for item in hop.inputs:
            if item.artifact:
                state = {True: "current", False: "changed since", None: "unknown"}[item.current]
                lines.append(f"  <- {item.role}: {item.ref} ({state})")
            else:
                lines.append(f"  <- {item.role}: {item.ref or item.path} (input not registered)")
    _emit(args, result.to_dict(), lines)
    return 0


def _cmd_impact(args: argparse.Namespace) -> int:
    from ...data import impact, read_registry, read_usage

    registry = read_registry(args.workspace, args.registry)
    usage = [read_usage(args.workspace, path) for path in args.usage]
    result = impact(args.workspace, registry, args.ref, usage)
    lines = [
        f"derived   data:{item.id} (from data:{item.via}, {item.receipt_kind}, depth {item.depth})"
        + (" OUTDATED" if item.outdated else "")
        for item in result.derived
    ]
    lines += [
        f"consumer  {item.consumer} uses {item.use}" + (" OUTDATED" if item.outdated else "")
        for item in result.consumers
    ]
    if not lines:
        lines.append("nothing downstream is recorded")
    _emit(args, result.to_dict(), lines)
    return 0


def _guard(command):
    def run(args: argparse.Namespace) -> int:
        from ...data import DataError

        try:
            return command(args)
        except DataError as exc:
            print(f"error [{exc.code}]: {exc}", file=sys.stderr)
            return 1 if exc.code in _STATE_CODES else 2

    return run


def register(subparsers) -> None:
    parser = subparsers.add_parser("data", help="Scientific data: status, lock, verify, show, trace, impact")
    nested = parser.add_subparsers(dest="data_command", required=True)

    def add(name: str, help_text: str, command) -> argparse.ArgumentParser:
        sub = nested.add_parser(name, help=help_text)
        sub.add_argument("--workspace", default=".", help="workspace root (default: current directory)")
        sub.add_argument("--registry", default="docforge.data.json", help="workspace-relative registry file")
        sub.add_argument("--lock", default="docforge.data.lock.json", help="workspace-relative lock file")
        sub.add_argument("--json", action="store_true", help="print JSON instead of text")
        sub.set_defaults(handler=_guard(command))
        return sub

    add("status", "Lock state of every artifact (exit 0)", _cmd_status)
    lock = add("lock", "Show the candidate lock diff; write it only with --accept", _cmd_lock)
    lock.add_argument("--accept", action="store_true", help="write the candidate lock")
    add("verify", "Exit 1 unless every artifact is current", _cmd_verify)
    show = add("show", "Resolve one data reference and print its inspection record", _cmd_show)
    show.add_argument("ref", help="data:<id>[@version][#selector]")
    show.add_argument("--draft", action="store_true", help="resolve stale or unlocked data from the current files")
    trace = add("trace", "Upstream lineage of a data artifact", _cmd_trace)
    trace.add_argument("ref")
    impact = add("impact", "Derived artifacts and recorded consumers of a data artifact", _cmd_impact)
    impact.add_argument("ref")
    impact.add_argument("--usage", action="append", default=[], help="workspace-relative docforge.usage.v1 file (repeatable)")
    # The innermost parser's handler wins; this one only satisfies the command hook.
    parser.set_defaults(handler=_no_sub_command)


def _no_sub_command(args: argparse.Namespace) -> int:
    print("error: choose a data sub-command: status, lock, verify, show, trace, impact", file=sys.stderr)
    return 2
