"""Users, tokens, the authorization decision and its log."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from docforge.cli import main
from docforge.protected import (
    PERMISSIONS, AccessLogError, AuthenticationError, AuthorizationError, add_user, authenticate, authorize, define_role,
    disable_user, init_access, rotate_token, set_roles, verify_log,
)


@pytest.fixture
def store(tmp_path: Path):
    root = tmp_path / "access"
    return root, authenticate(root, init_access(root, "root-user"))


def test_token_is_shown_once_and_only_a_salted_hash_is_stored(store) -> None:
    root, admin = store
    first = add_user(admin, "ann", [("reader", "workspace:study")])
    second = add_user(admin, "bob", [("reader", "*")])
    text = (root / "access.json").read_text()
    for token in (first, second):
        assert token[21:] not in text
    records = [user["tokens"][0] for user in json.loads(text)["users"].values()]
    assert len({item["salt"] for item in records}) == len(records)
    if os.name == "posix":
        assert (root / "access.json").stat().st_mode & 0o077 == 0
        assert (root / "access.log").stat().st_mode & 0o077 == 0


def test_every_permission_is_separate_and_scoped_to_its_resource(store) -> None:
    root, admin = store
    for permission in PERMISSIONS:
        define_role(admin, f"only-{permission}", [permission])
        user = authenticate(root, add_user(admin, f"user-{permission}", [(f"only-{permission}", "workspace:study*")]))
        assert [item for item in PERMISSIONS if authorize(user, item, "workspace:study")] == [permission]
        assert not authorize(user, permission, "workspace:other")
        assert not authorize(user, permission)


@pytest.mark.parametrize("token", ["", "x", "dfu_" + "0" * 16 + "_" + "A" * 43, None, "dfu_" + "é" * 60, "d" * 10_000])
def test_invalid_tokens_are_refused_alike(store, token) -> None:
    with pytest.raises(AuthenticationError, match="^invalid token$"):
        authenticate(store[0], token)


def test_wrong_secret_expiry_rotation_and_disabling_refuse(store, monkeypatch) -> None:
    root, admin = store
    token = add_user(admin, "ann", [("reader", "*")], ttl=60)
    session = authenticate(root, token)
    with pytest.raises(AuthenticationError):
        authenticate(root, token[:-1] + ("A" if token[-1] != "A" else "B"))
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: now + 61)
        with pytest.raises(AuthenticationError):
            authenticate(root, token)
        assert not authorize(session, "read", "workspace:study")
    fresh = rotate_token(admin, "ann")
    with pytest.raises(AuthenticationError):
        authenticate(root, token)
    assert not authorize(session, "read", "workspace:study")  # a live session ends with its token
    session = authenticate(root, fresh)
    assert authorize(session, "read", "workspace:study")
    set_roles(admin, "ann", [])
    assert not authorize(session, "read", "workspace:study")
    disable_user(admin, "ann")
    with pytest.raises(AuthenticationError):
        authenticate(root, fresh)


def test_only_policy_administrators_change_users_and_refusals_are_logged(store) -> None:
    root, admin = store
    user = authenticate(root, add_user(admin, "ann", [("maintainer", "*")]))
    before = (root / "access.json").read_bytes()
    with pytest.raises(AuthorizationError):
        set_roles(user, "ann", [("admin", "*")])
    assert (root / "access.json").read_bytes() == before
    last = json.loads((root / "access.log").read_text().splitlines()[-1])
    assert (last["principal"], last["permission"], last["allowed"]) == ("ann", "policy-admin", False)


@pytest.mark.parametrize("damage", ["edit", "delete", "reorder", "torn"])
def test_log_tampering_is_detected(store, damage: str) -> None:
    root, admin = store
    for index in range(3):
        authorize(admin, "read", f"workspace:w{index}")
    log = root / "access.log"
    good = verify_log(root)
    assert good.ok and good.entries == 4
    lines = log.read_bytes().splitlines(keepends=True)
    if damage == "edit":
        lines[1] = lines[1].replace(b'"allowed": false', b'"allowed": true')
    elif damage == "delete":
        del lines[1]
    elif damage == "reorder":
        lines[1], lines[2] = lines[2], lines[1]
    else:
        lines[-1] = lines[-1][:20]
    log.write_bytes(b"".join(lines))
    assert not verify_log(root).ok
    if damage == "torn":
        with pytest.raises(AccessLogError):  # fail closed
            authorize(admin, "read", "workspace:w")


def test_removing_the_newest_entries_needs_a_recorded_head_to_detect(store) -> None:
    root, admin = store
    authorize(admin, "read", "workspace:one")
    head = verify_log(root).head
    log = root / "access.log"
    log.write_bytes(b"".join(log.read_bytes().splitlines(keepends=True)[:-1]))
    assert verify_log(root).ok  # a shorter chain is still a chain
    assert not verify_log(root, expected_head=head).ok


def test_bad_names_and_unknown_permissions_are_errors(store) -> None:
    _, admin = store
    for call in (lambda: add_user(admin, "../x", []), lambda: add_user(admin, "x", [("nobody", "*")]),
                 lambda: authorize(admin, "everything"), lambda: authorize(admin, "read", "a\nb")):
        with pytest.raises(ValueError):
            call()


def test_command_line_users_and_decisions(tmp_path: Path, capsys, monkeypatch) -> None:
    root = str(tmp_path / "access")
    assert main(["protected", "init", "--access-root", root, "--admin", "boss"]) == 0
    monkeypatch.setenv("DOCFORGE_TOKEN", json.loads(capsys.readouterr().out)["token"])
    assert main(["protected", "user", "add", "ann", "--role", "reader=workspace:study", "--access-root", root]) == 0
    (tmp_path / "token").write_text(json.loads(capsys.readouterr().out)["token"] + "\n")
    monkeypatch.delenv("DOCFORGE_TOKEN")
    shared = ["--access-root", root, "--token-file", str(tmp_path / "token")]
    assert main(["protected", "check", "read", "workspace:study", *shared]) == 0
    assert main(["protected", "check", "release", "release:v1", *shared]) == 1
    assert main(["protected", "user", "add", "eve", *shared]) == 1
    assert main(["protected", "log-verify", "--access-root", root]) == 0
    assert "Traceback" not in capsys.readouterr().err
