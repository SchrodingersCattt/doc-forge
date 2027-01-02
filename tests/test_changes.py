"""Executable acceptance for isolated change sets, sessions, threads and agent tools."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import docforge.changes.store as store_module
from docforge.changes import (
    Anchor, ChangeConflict, ChangeError, ChangeStore, ReviewStore, SessionStore, SourceEdit, dispatch, tool_descriptors,
)
from docforge.cli import main
from docforge.contracts import digest_bytes, digest_file


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "paper").mkdir(parents=True)
    (root / "paper/a.md").write_bytes(b"alpha\r\n")
    (root / "b.md").write_bytes(b"beta\n")
    return root


def _edit(ws: Path, path: str, text: str | None) -> SourceEdit:
    return SourceEdit(path, digest_file(ws / path), text)


def _tree(ws: Path) -> dict[str, bytes]:
    return {
        item.relative_to(ws).as_posix(): item.read_bytes()
        for item in ws.rglob("*") if item.is_file() and ".docforge" not in item.parts
    }


def _three(ws: Path) -> str:
    edits = [_edit(ws, "paper/a.md", "alpha 2\r\n"), SourceEdit("new/deep/c.md", None, "gamma\n"), _edit(ws, "b.md", None)]
    return ChangeStore(ws).propose(edits=edits, author="ann", note="why", session="task-1").id


# Change sets ----------------------------------------------------------------

def test_proposal_is_isolated_and_survives_reopening(ws):
    before = _tree(ws)
    change_id = _three(ws)
    assert _tree(ws) == before
    change = ChangeStore(ws).read(change_id)
    assert (change.status, change.author, change.note, change.session) == ("proposed", "ann", "why", "task-1")
    assert [item.operation for item in change.edits] == ["modify", "create", "delete"]
    assert ChangeStore(ws).check(change_id) == ()
    assert [item.id for item in ChangeStore(ws).list()] == [change_id]


def test_accept_applies_every_edit_exactly_and_records_the_actor(ws):
    change_id = _three(ws)
    accepted = ChangeStore(ws).accept(change_id, actor="lead")
    assert accepted.status == "accepted" and accepted.decision["actor"] == "lead"
    assert _tree(ws) == {"paper/a.md": b"alpha 2\r\n", "new/deep/c.md": b"gamma\n"}
    assert ChangeStore(ws).recover() == ()
    with pytest.raises(ChangeError, match="already accepted"):
        ChangeStore(ws).accept(change_id, actor="lead")


@pytest.mark.parametrize("damage, code", [
    (lambda ws: (ws / "paper/a.md").write_text("other"), "base_moved"),
    (lambda ws: (ws / "paper/a.md").unlink(), "deleted"),
    (lambda ws: ((ws / "new/deep").mkdir(parents=True), (ws / "new/deep/c.md").write_text("x")), "created"),
    (lambda ws: (ws / "new").write_text("a file"), "not_a_directory"),
])
def test_conflict_refuses_the_whole_change_set(ws, damage, code):
    change_id = _three(ws)
    damage(ws)
    before = _tree(ws)
    assert [item.code for item in ChangeStore(ws).check(change_id)] == [code]
    with pytest.raises(ChangeConflict) as caught:
        ChangeStore(ws).accept(change_id, actor="lead")
    assert [item.code for item in caught.value.conflicts] == [code]
    assert _tree(ws) == before and ChangeStore(ws).read(change_id).status == "proposed"


def test_second_overlapping_proposal_is_stale_and_an_independent_one_is_not(ws):
    store = ChangeStore(ws)
    first = store.propose(edits=[_edit(ws, "b.md", "one\n")], author="a")
    second = store.propose(edits=[_edit(ws, "b.md", "two\n")], author="b")
    other = store.propose(edits=[_edit(ws, "paper/a.md", "three\n")], author="c")
    store.accept(first.id, actor="lead")
    with pytest.raises(ChangeConflict):
        store.accept(second.id, actor="lead")
    store.accept(other.id, actor="lead")
    assert _tree(ws) == {"b.md": b"one\n", "paper/a.md": b"three\n"}


def test_reject_needs_actor_and_reason_and_blocks_acceptance(ws):
    store, change_id = ChangeStore(ws), _three(ws)
    with pytest.raises(ChangeError):
        store.reject(change_id, actor="lead", reason=" ")
    assert store.reject(change_id, actor="lead", reason="wrong").decision["reason"] == "wrong"
    with pytest.raises(ChangeError, match="already rejected"):
        store.accept(change_id, actor="lead")
    assert (ws / "b.md").exists()


def test_accept_needs_an_actor(ws):
    with pytest.raises(ChangeError):
        ChangeStore(ws).accept(_three(ws), actor="")


@pytest.mark.parametrize("path", [
    "../x.md", "paper/../../x.md", "/etc/x.md", "C:\\x.md", "C:x.md", "a.md:stream", "..\\x.md",
    ".docforge/changes/context.json", ".GIT/config", ".docforge./x", "sub/.git/hooks/pre-commit", "", "paper/a.md\n",
])
def test_hostile_paths_are_refused_at_proposal(ws, path):
    with pytest.raises(ValueError):
        ChangeStore(ws).propose(edits=[SourceEdit(path, None, "x")], author="a")
    assert ChangeStore(ws).list() == ()


def test_link_swapped_in_after_proposal_is_a_path_escape(ws, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.md").write_bytes(b"alpha\r\n")
    store = ChangeStore(ws)
    change = store.propose(edits=[_edit(ws, "paper/a.md", "evil")], author="a")
    (ws / "paper/a.md").unlink()
    (ws / "paper").rmdir()
    try:
        (ws / "paper").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this platform does not allow creating symlinks")
    assert [item.code for item in store.check(change.id)] == ["path_escape"]
    with pytest.raises(ChangeConflict):
        store.accept(change.id, actor="lead")
    assert (outside / "a.md").read_bytes() == b"alpha\r\n"


def test_duplicate_and_empty_edits_are_refused(ws):
    with pytest.raises(ChangeError):
        ChangeStore(ws).propose(edits=[], author="a")
    with pytest.raises(ChangeError, match="twice"):
        ChangeStore(ws).propose(edits=[_edit(ws, "b.md", "1"), SourceEdit("./B.md", None, "2")], author="a")


def test_tampered_proposal_is_refused(ws):
    change_id = _three(ws)
    record = ws / ".docforge/changes/sets" / f"{change_id}.json"
    record.write_text(record.read_text(encoding="utf-8").replace("gamma", "delta"), encoding="utf-8")
    with pytest.raises(ChangeError) as caught:
        ChangeStore(ws).accept(change_id, actor="lead")
    assert caught.value.code == "change.tampered" and (ws / "b.md").exists()


def test_failed_write_restores_every_source(ws, monkeypatch):
    change_id, before = _three(ws), _tree(ws)
    real = ChangeStore._install

    def fail_late(self, name, index, entry):
        if index == 2:
            raise OSError("disk full")
        real(self, name, index, entry)

    monkeypatch.setattr(ChangeStore, "_install", fail_late)
    with pytest.raises(ChangeError) as caught:
        ChangeStore(ws).accept(change_id, actor="lead")
    assert caught.value.code == "change.apply_failed"
    assert _tree(ws) == before and not (ws / "new").exists()
    monkeypatch.undo()
    assert ChangeStore(ws).accept(change_id, actor="lead").status == "accepted"


_KILLED = """
import os, sys
import docforge.changes.store as s
root, change, step = sys.argv[1], sys.argv[2], int(sys.argv[3])
real = s.ChangeStore._install
def install(self, name, index, entry):
    if index == step:
        os._exit(9)
    real(self, name, index, entry)
s.ChangeStore._install = install
if step == 3:
    s.ChangeStore._drop_journal = lambda self, name: os._exit(9)
if step == -1:
    write = s.State.write
    def dying(self, path, payload):
        if path.name == "journal.json":
            os._exit(9)
        write(self, path, payload)
    s.State.write = dying
s.ChangeStore(root).accept(change, actor="lead")
"""


def _kill_during_accept(ws: Path, change_id: str, step: int) -> None:
    env = {**os.environ, "PYTHONPATH": str(Path(store_module.__file__).parents[2])}
    done = subprocess.run([sys.executable, "-c", _KILLED, str(ws), change_id, str(step)], env=env, timeout=60)
    assert done.returncode == 9


@pytest.mark.parametrize("step, action", [
    (-1, "discarded"), (0, "rolled_back"), (1, "rolled_back"), (2, "rolled_back"), (3, "completed"),
])
def test_recovery_after_the_process_dies_is_all_or_nothing(ws, step, action):
    change_id, before = _three(ws), _tree(ws)
    _kill_during_accept(ws, change_id, step)
    if step == 2:
        assert _tree(ws) != before  # really interrupted half way
    assert [(item.id, item.action) for item in ChangeStore(ws).recover()] == [(change_id, action)]
    if action == "completed":
        assert ChangeStore(ws).read(change_id).status == "accepted"
        assert _tree(ws) == {"paper/a.md": b"alpha 2\r\n", "new/deep/c.md": b"gamma\n"}
    else:
        assert _tree(ws) == before and ChangeStore(ws).read(change_id).status == "proposed"
        assert ChangeStore(ws).accept(change_id, actor="lead").status == "accepted"
    assert ChangeStore(ws).recover() == ()


def test_recovery_never_overwrites_a_later_edit(ws):
    change_id = _three(ws)
    _kill_during_accept(ws, change_id, 2)
    (ws / "paper/a.md").write_bytes(b"edited by hand\n")
    before = _tree(ws)
    (result,) = ChangeStore(ws).recover()
    assert result.action == "blocked" and "paper/a.md" in result.detail
    with pytest.raises(ChangeError) as caught:
        ChangeStore(ws).accept(change_id, actor="lead")
    assert caught.value.code == "change.recovery_blocked" and _tree(ws) == before


def test_concurrent_acceptance_of_rival_proposals_has_one_winner(ws):
    store = ChangeStore(ws)
    ids = [store.propose(edits=[_edit(ws, "b.md", f"{n}\n")], author="a").id for n in range(6)]
    outcomes: list[str] = []

    def run(change_id: str) -> None:
        try:
            outcomes.append(ChangeStore(ws).accept(change_id, actor="lead").status)
        except ChangeConflict:
            outcomes.append("conflict")

    threads = [threading.Thread(target=run, args=(item,)) for item in ids]
    [item.start() for item in threads]
    [item.join() for item in threads]
    assert sorted(outcomes) == ["accepted"] + ["conflict"] * 5


# Sessions -------------------------------------------------------------------

def test_sessions_resume_and_notes_stay_provisional_until_accepted(ws):
    SessionStore(ws).open()
    SessionStore(ws).open("task-1", title="Rewrite")
    note = SessionStore(ws).add_note("task-1", "Maybe the trend is linear.", author="agent")
    store = SessionStore(ws)
    assert [(item.name, item.kind) for item in store.list()] == [("main", "main"), ("task-1", "task")]
    assert store.open("task-1").notes == (note,) and store.open("task-1").title == "Rewrite"
    assert store.context() == () and store.provisional("main") == ()
    with pytest.raises(ChangeError):
        store.accept_note("task-1", note.id, actor="")
    with pytest.raises(ChangeError):
        store.accept_note("main", note.id, actor="lead")
    entry = store.accept_note("task-1", note.id, actor="lead")
    assert (entry.author, entry.accepted_by, entry.session) == ("agent", "lead", "task-1")
    assert SessionStore(ws).context() == (entry,) and store.provisional("task-1") == ()
    with pytest.raises(ChangeError, match="already accepted"):
        store.accept_note("task-1", note.id, actor="lead")
    store.retract(entry.id, actor="lead", reason="wrong")
    assert store.context() == () and store.context(include_retracted=True)[0].retraction["reason"] == "wrong"


def test_closed_session_refuses_notes_until_resumed(ws):
    store = SessionStore(ws)
    store.open("task-1")
    store.close("task-1")
    with pytest.raises(ChangeError) as caught:
        store.add_note("task-1", "x", author="a")
    assert caught.value.code == "session.closed"
    store.open("task-1")
    store.add_note("task-1", "x", author="a")
    with pytest.raises(ChangeError):
        store.open("../escape")


# Review threads -------------------------------------------------------------

def _thread(ws: Path, quote: str = "beta"):
    return ReviewStore(ws).open("b.md", digest_file(ws / "b.md"), Anchor("block", "intro.p1", quote), author="r", text="Why?")


def test_thread_open_reply_resolve(ws):
    thread = _thread(ws)
    ReviewStore(ws).reply(thread.id, author="a", text="Because.")
    read = ReviewStore(ws).read(thread.id)
    assert read.state == "open" and [item.author for item in read.comments] == ["r", "a"]
    assert ReviewStore(ws).resolve(thread.id, actor="r").state == "resolved"
    with pytest.raises(ChangeError):
        ReviewStore(ws).resolve(thread.id, actor="r")


def test_changed_source_never_remaps_a_thread(ws):
    thread = _thread(ws)
    (ws / "b.md").write_bytes(b"intro\n\nbeta\n")
    read = ReviewStore(ws).read(thread.id)
    assert read.state == "outdated" and (read.source_digest, read.anchor) == (thread.source_digest, thread.anchor)
    (ws / "b.md").write_bytes(b"something else\n")
    assert ReviewStore(ws).read(thread.id).state == "unresolved"
    (ws / "b.md").unlink()
    assert ReviewStore(ws).read(thread.id).state == "unresolved"
    (ws / "b.md").write_bytes(b"beta again\n")
    moved = ReviewStore(ws).reanchor(thread.id, digest_file(ws / "b.md"), Anchor("block", "p2", "beta"), actor="r")
    assert ReviewStore(ws).read(thread.id).state == "open" and moved.history[0]["moved_by"] == "r"


def test_thread_on_stale_version_or_bad_anchor_is_refused(ws):
    with pytest.raises(ChangeError) as caught:
        ReviewStore(ws).open("b.md", digest_bytes(b"old"), Anchor("block", "p1"), author="r", text="x")
    assert caught.value.code == "review.stale"
    with pytest.raises(ChangeError):
        _thread(ws, quote="not there")
    with pytest.raises(ChangeError):
        Anchor("line", "12")
    with pytest.raises(ChangeError):
        ReviewStore(ws).open("../b.md", digest_bytes(b"old"), Anchor("block", "p1"), author="r", text="x")


# Agent tools ----------------------------------------------------------------

def test_tool_descriptors_are_json_schema_and_hide_acceptance():
    names = {item["name"] for item in tool_descriptors()}
    assert names == {"docforge_list", "docforge_inspect", "docforge_propose", "docforge_comment", "docforge_note"}
    assert "docforge_accept" in {item["name"] for item in tool_descriptors({"read", "accept"})}
    for item in tool_descriptors():
        assert item["input_schema"]["additionalProperties"] is False
        assert not {"actor", "session", "permissions"} & set(item["input_schema"]["properties"])
    json.dumps(tool_descriptors())
    with pytest.raises(ChangeError):
        tool_descriptors({"admin"})


def test_agent_round_trip_uses_the_same_services(ws):
    source = dispatch(ws, "docforge_inspect", {"kind": "source", "target": "b.md"}, actor="bot")["result"]
    proposed = dispatch(ws, "docforge_propose", {
        "edits": [{"path": "b.md", "base_digest": source["digest"], "text": "beta 2\n"}], "note": "n",
    }, actor="bot", session="task-1")["result"]
    change = ChangeStore(ws).read(proposed["id"])
    assert (change.author, change.session) == ("bot", "task-1") and (ws / "b.md").read_bytes() == b"beta\n"
    call = {"change": change.id}
    assert dispatch(ws, "docforge_accept", call, actor="bot")["error"]["code"] == "tool.forbidden"
    assert dispatch(ws, "docforge_accept", call, actor="bot", permissions={"accept"})["ok"]
    assert (ws / "b.md").read_bytes() == b"beta 2\n"
    thread = dispatch(ws, "docforge_comment", {
        "path": "b.md", "source_digest": digest_file(ws / "b.md"), "anchor_kind": "block", "anchor_id": "p1", "text": "ok?",
    }, actor="bot")["result"]
    dispatch(ws, "docforge_comment", {"thread": thread["id"], "text": "yes"}, actor="bot")
    assert len(ReviewStore(ws).read(thread["id"]).comments) == 2


def test_agent_sees_accepted_context_and_only_its_own_provisional_notes(ws):
    dispatch(ws, "docforge_note", {"text": "mine"}, actor="bot", session="task-1")
    dispatch(ws, "docforge_note", {"text": "secret guess"}, actor="bot", session="task-2")
    store = SessionStore(ws)
    store.open()
    store.accept_note("main", store.add_note("main", "fact", author="a").id, actor="lead")
    view = dispatch(ws, "docforge_inspect", {"kind": "session"}, actor="bot", session="task-1")["result"]
    assert [item["text"] for item in view["provisional_notes"]] == ["mine"]
    assert [item["text"] for item in view["accepted_context"]] == ["fact"]
    store.close("task-1")
    refused = dispatch(ws, "docforge_note", {"text": "x"}, actor="bot", session="task-1")
    assert refused["error"]["code"] == "session.closed"


def test_agent_cannot_reach_data_configuration_or_state(ws):
    (ws / "data.csv").write_text("x\n1\n")
    (ws / "table.md").write_text("protected\n")
    (ws / "docforge.data.json").write_text(json.dumps({
        "schema": "docforge.data.v1", "artifacts": [{"id": "table", "path": "table.md"}],
    }))
    for path in ("data.csv", "table.md", "docforge.data.json", ".docforge/changes/context.json", "../b.md", ".hidden/x.md"):
        result = dispatch(ws, "docforge_inspect", {"kind": "source", "target": path}, actor="bot")
        assert result["error"]["code"] in {"tool.forbidden", "change.path"}, (path, result)
    change = ChangeStore(ws).propose(edits=[_edit(ws, "table.md", "private value\n")], author="human")
    assert "private value" not in json.dumps(dispatch(ws, "docforge_inspect", {"kind": "change", "target": change.id}, actor="bot"))
    (ws / "docforge.data.json").write_text("{broken")
    assert dispatch(ws, "docforge_inspect", {"kind": "source", "target": "b.md"}, actor="bot")["error"]["code"] == "tool.forbidden"


@pytest.mark.parametrize("name, arguments", [
    ("nope", {}), ("docforge_list", {}), ("docforge_list", {"kind": "secrets"}), ("docforge_list", []),
    ("docforge_note", {"text": "x", "actor": "lead"}), ("docforge_propose", {"edits": []}),
    ("docforge_propose", {"edits": [{"path": "b.md", "base_digest": 3, "text": ""}]}),
    ("docforge_comment", {"text": "x"}), ("docforge_inspect", {"kind": "change", "target": "../../x"}),
])
def test_invalid_tool_calls_return_an_error(ws, name, arguments):
    assert dispatch(ws, name, arguments, actor="bot")["ok"] is False


# CLI ------------------------------------------------------------------------

def test_cli_propose_check_accept_and_tools(ws, tmp_path, capsys):
    (tmp_path / "new.md").write_bytes(b"cli\r\n")
    base = ["changes", "--workspace", str(ws)]
    assert main([*base, "propose", "--edit", f"b.md={tmp_path / 'new.md'}", "--author", "ann"]) == 0
    change_id = json.loads(capsys.readouterr().out)["id"]
    assert main([*base, "check", change_id]) == 0
    assert main([*base, "accept", change_id, "--actor", "lead"]) == 0
    assert (ws / "b.md").read_bytes() == b"cli\r\n"
    assert main([*base, "propose", "--edit", f"b.md={tmp_path / 'new.md'}", "--base", f"b.md={digest_bytes(b'old')}", "--author", "a"]) == 0
    capsys.readouterr()
    stale = ChangeStore(ws).list(status="proposed")[0].id
    assert main([*base, "check", stale]) == 1
    assert main([*base, "accept", stale, "--actor", "lead"]) == 1
    assert main([*base, "show", "../../x"]) == 2
    capsys.readouterr()
    assert main([*base, "tools"]) == 0
    assert "docforge_accept" not in capsys.readouterr().out
    call = tmp_path / "call.json"
    call.write_text(json.dumps({"change": stale}))
    assert main([*base, "tools", "--call", "docforge_accept", "--arguments", str(call), "--actor", "bot"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "tool.forbidden"


def test_cli_session_note_context_and_thread(ws, capsys):
    base = ["changes", "--workspace", str(ws)]
    assert main([*base, "session", "open", "task-1"]) == 0
    capsys.readouterr()
    assert main([*base, "note", "a guess", "--session", "task-1", "--author", "ann"]) == 0
    note = json.loads(capsys.readouterr().out)["id"]
    assert main([*base, "note", "--session", "task-1", "--accept", note]) == 2
    assert main([*base, "note", "--session", "task-1", "--accept", note, "--actor", "lead"]) == 0
    capsys.readouterr()
    assert main([*base, "context"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["accepted_by"] == "lead"
    assert main([*base, "thread", "open", "b.md", "--block", "p1", "--text", "?", "--author", "r"]) == 0
    thread = json.loads(capsys.readouterr().out)["id"]
    (ws / "b.md").write_text("changed\n")
    assert main([*base, "thread", "list"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["state"] == "outdated"
    assert main([*base, "thread", "resolve", thread, "--actor", "r"]) == 0
    assert main([*base, "recover"]) == 0
