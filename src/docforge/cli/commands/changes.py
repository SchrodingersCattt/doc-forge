"""``docforge changes``: proposals, sessions, review threads, agent tools and Word review import.

Thin command over ``docforge.changes``.  Exit codes: 0 success; 1 when the
state of the workspace refuses the request (a conflict, a changed source, a
blocked recovery, an unsupported review); 2 for usage errors.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

_USAGE_CODES = frozenset({"change.invalid", "change.path", "change.unknown", "review.anchor", "tool.permission"})


def _emit(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _read_text(path: str) -> str:
    data = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
    return data.decode("utf-8")


def _cmd_propose(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore, SourceEdit
    from ...contracts import digest_file

    def base(path: str) -> str:
        if path in args.base_digests:
            return args.base_digests[path]
        return digest_file(Path(args.workspace) / SourceEdit(path, None, "").path)

    args.base_digests = dict(_pair(item, "--base") for item in args.base)
    edits = [SourceEdit(path, base(path), _read_text(text)) for path, text in (_pair(item, "--edit") for item in args.edit)]
    edits += [SourceEdit(path, None, _read_text(text)) for path, text in (_pair(item, "--create") for item in args.create)]
    edits += [SourceEdit(path, base(path), None) for path in args.delete]
    unused = set(args.base_digests) - {item.path for item in edits}
    if unused:
        raise ValueError(f"--base names a path that is not edited: {', '.join(sorted(unused))}")
    store = ChangeStore(args.workspace)
    change = store.propose(edits, author=args.author, note=args.note, session=args.session)
    _emit({**change.to_dict(), "conflicts": [item.to_dict() for item in store.check(change.id)]})
    return 0


def _pair(value: str, option: str) -> tuple[str, str]:
    left, separator, right = value.partition("=")
    if not separator or not left or not right:
        raise ValueError(f"{option} takes PATH=VALUE, got {value!r}")
    return left, right


def _cmd_list(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    for item in ChangeStore(args.workspace).list(status=args.status):
        print(f"{item.id}  {item.status:<8}  {item.author}  {', '.join(edit.path for edit in item.edits)}")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    _emit(ChangeStore(args.workspace).read(args.id).to_dict())
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    conflicts = ChangeStore(args.workspace).check(args.id)
    _emit([item.to_dict() for item in conflicts])
    return 1 if conflicts else 0


def _cmd_accept(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    change = ChangeStore(args.workspace).accept(args.id, actor=args.actor)
    print(f"accepted {change.id}: {', '.join(edit.path for edit in change.edits)}")
    return 0


def _cmd_reject(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    print(f"rejected {ChangeStore(args.workspace).reject(args.id, actor=args.actor, reason=args.reason).id}")
    return 0


def _cmd_recover(args: argparse.Namespace) -> int:
    from ...changes import ChangeStore

    results = ChangeStore(args.workspace).recover()
    _emit([asdict(item) for item in results])
    return 1 if any(item.action == "blocked" for item in results) else 0


def _cmd_session(args: argparse.Namespace) -> int:
    from ...changes import SessionStore

    store = SessionStore(args.workspace)
    if args.action == "list":
        _emit([item.to_dict() for item in store.list()])
    elif args.action == "close":
        _emit(store.close(args.name).to_dict())
    else:
        session = store.open(args.name, title=args.title)
        _emit({**session.to_dict(), "provisional_notes": [asdict(item) for item in store.provisional(args.name)]})
    return 0


def _cmd_note(args: argparse.Namespace) -> int:
    from ...changes import SessionStore

    store = SessionStore(args.workspace)
    if args.accept:
        if not args.actor or args.text:
            raise ValueError("accepting a note takes --actor and no text")
        _emit(asdict(store.accept_note(args.session, args.accept, actor=args.actor)))
    else:
        if not args.author or not args.text:
            raise ValueError("adding a note takes a text and --author")
        _emit(asdict(store.add_note(args.session, args.text, author=args.author)))
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    from ...changes import SessionStore

    store = SessionStore(args.workspace)
    if args.retract:
        _emit(asdict(store.retract(args.retract, actor=args.actor or "", reason=args.reason)))
    else:
        _emit([asdict(item) for item in store.context()])
    return 0


def _cmd_thread(args: argparse.Namespace) -> int:
    from ...changes import Anchor, ReviewStore
    from ...contracts import digest_file

    store = ReviewStore(args.workspace)
    if args.action == "list":
        _emit([item.to_dict() for item in store.list(path=args.path)])
        return 0
    if args.action == "open":
        digest = args.digest or digest_file(Path(args.workspace) / args.path)
        anchor = Anchor("occurrence" if args.occurrence else "block", args.occurrence or args.block, args.quote)
        thread = store.open(args.path, digest, anchor, author=args.author, text=args.text, session=args.session)
    elif args.action == "reply":
        thread = store.reply(args.id, author=args.author, text=args.text)
    else:
        thread = store.resolve(args.id, actor=args.actor, reason=args.reason)
    _emit(store.read(thread.id).to_dict())
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    from ...changes import DEFAULT_PERMISSIONS, dispatch, tool_descriptors

    permissions = set(args.allow) if args.allow else set(DEFAULT_PERMISSIONS)
    if not args.call:
        _emit({"schema": "docforge.agent-tools.v1", "tools": tool_descriptors(permissions)})
        return 0
    if not args.actor:
        raise ValueError("--call needs --actor")
    arguments = json.loads(_read_text(args.arguments))
    result = dispatch(args.workspace, args.call, arguments, actor=args.actor, session=args.session, permissions=permissions)
    _emit(result)
    return 0 if result["ok"] else 1


def _cmd_baseline(args: argparse.Namespace) -> int:
    from ...changes import record_baseline

    _emit(asdict(record_baseline(args.workspace, args.docx, args.source, actor=args.actor)))
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    from ...changes import import_word_review
    from ...contracts import digest_file, is_digest

    baseline = args.baseline if is_digest(args.baseline) else digest_file(args.baseline)
    _emit(import_word_review(
        args.workspace, args.reviewed, baseline=baseline, author=args.author, note=args.note, session=args.session,
    ).to_dict())
    return 0


def _run(args: argparse.Namespace) -> int:
    from ...changes import ChangeError

    try:
        return args.changes_handler(args)
    except ChangeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2 if exc.code in _USAGE_CODES else 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("changes", help="Propose, review, accept and recover source changes")
    parser.add_argument("--workspace", default=".", help="workspace root (default: current directory)")
    parser.set_defaults(handler=_run)
    actions = parser.add_subparsers(dest="changes_command", required=True)

    def add(name: str, handler, help_text: str) -> argparse.ArgumentParser:
        item = actions.add_parser(name, help=help_text)
        item.set_defaults(changes_handler=handler)
        return item

    item = add("propose", _cmd_propose, "store a proposal without changing any source")
    item.add_argument("--edit", action="append", default=[], metavar="PATH=FILE", help="new text for an existing source")
    item.add_argument("--create", action="append", default=[], metavar="PATH=FILE", help="text of a new source")
    item.add_argument("--delete", action="append", default=[], metavar="PATH")
    item.add_argument("--base", action="append", default=[], metavar="PATH=DIGEST", help="digest the text was made from (default: the file as it is now)")
    item.add_argument("--author", required=True)
    item.add_argument("--note", default="")
    item.add_argument("--session")

    item = add("list", _cmd_list, "list change sets")
    item.add_argument("--status", choices=("proposed", "accepted", "rejected"))
    add("show", _cmd_show, "print one change set").add_argument("id")
    add("check", _cmd_check, "list conflicts; exit 1 when there are any").add_argument("id")
    item = add("accept", _cmd_accept, "apply a proposal to the sources")
    item.add_argument("id")
    item.add_argument("--actor", required=True)
    item = add("reject", _cmd_reject, "close a proposal without applying it")
    item.add_argument("id")
    item.add_argument("--actor", required=True)
    item.add_argument("--reason", required=True)
    add("recover", _cmd_recover, "undo or finish interrupted acceptances")

    item = add("session", _cmd_session, "open or resume, close, or list sessions")
    item.add_argument("action", choices=("open", "close", "list"))
    item.add_argument("name", nargs="?", default="main")
    item.add_argument("--title", default="")
    item = add("note", _cmd_note, "add a provisional note, or accept one into the project context")
    item.add_argument("text", nargs="?", default="")
    item.add_argument("--session", default="main")
    item.add_argument("--author")
    item.add_argument("--accept", metavar="NOTE_ID")
    item.add_argument("--actor")
    item = add("context", _cmd_context, "print accepted project context, or retract an entry")
    item.add_argument("--retract", metavar="ENTRY_ID")
    item.add_argument("--actor")
    item.add_argument("--reason", default="")

    threads = add("thread", _cmd_thread, "review threads").add_subparsers(dest="action", required=True)
    item = threads.add_parser("list")
    item.add_argument("--path")
    item = threads.add_parser("open")
    item.add_argument("path")
    place = item.add_mutually_exclusive_group(required=True)
    place.add_argument("--block")
    place.add_argument("--occurrence")
    item.add_argument("--digest", help="source version being commented on (default: the file as it is now)")
    item.add_argument("--quote", default="")
    item.add_argument("--text", required=True)
    item.add_argument("--author", required=True)
    item.add_argument("--session")
    item = threads.add_parser("reply")
    item.add_argument("id")
    item.add_argument("--text", required=True)
    item.add_argument("--author", required=True)
    item = threads.add_parser("resolve")
    item.add_argument("id")
    item.add_argument("--actor", required=True)
    item.add_argument("--reason", default="")

    item = add("tools", _cmd_tools, "print agent tool descriptors, or run one call")
    item.add_argument("--allow", action="append", choices=("read", "comment", "propose", "accept"), help="permission to grant (default: read, comment, propose)")
    item.add_argument("--call", metavar="NAME")
    item.add_argument("--arguments", default="-", metavar="FILE", help="JSON arguments of --call (default: standard input)")
    item.add_argument("--actor")
    item.add_argument("--session", default="main")

    item = add("baseline", _cmd_baseline, "record the DOCX sent for review and its source")
    item.add_argument("docx")
    item.add_argument("source")
    item.add_argument("--actor", required=True)
    item = add("import-docx", _cmd_import, "turn a reviewed DOCX into a proposal")
    item.add_argument("reviewed")
    item.add_argument("--baseline", required=True, help="the DOCX that was sent out, or its sha256 digest")
    item.add_argument("--author", required=True)
    item.add_argument("--note", default="")
    item.add_argument("--session")
