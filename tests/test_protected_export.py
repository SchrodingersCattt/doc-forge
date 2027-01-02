"""Exports and shares leave out protected data without naming it."""

from __future__ import annotations

import io
import json
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.protected import (
    AuthenticationError, AuthorizationError, add_user, authenticate, create_share, disable_user, export_release, export_share,
    export_workspace, init_access, open_share, revoke_share,
)

SECRETS = (b"hidden-trial", b"hidden_points", b"987654.25")


@pytest.fixture
def case(tmp_path: Path):
    root, access = tmp_path / "project", tmp_path / "access"
    root.mkdir()
    with recorded_run(root, id="observe") as run:
        run.write_table("hidden-trial", "raw/hidden_points.csv", [{"case": "a", "x": 987654.25}], key=["case"])
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text("# Title\n\nOpen text.\n")
    (root / "docforge.pipeline.json").write_text(json.dumps({
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {}},
    }))
    assert compile_targets(root, load_spec(root), BuildRequest()).success
    admin = authenticate(access, init_access(access, "boss"))

    def user(name: str, *roles: tuple[str, str]):
        return authenticate(access, add_user(admin, name, list(roles)))

    return SimpleNamespace(root=root, access=access, admin=admin, user=user, out=tmp_path / "out", spec=load_spec(root),
                           release=root / "dist")


def _bytes(folder: Path) -> bytes:
    return b"\n".join(path.relative_to(folder).as_posix().encode() + b"\n" + path.read_bytes()
                      for path in sorted(folder.rglob("*")) if path.is_file())


def test_workspace_export_omits_protected_data_and_every_mention(case) -> None:
    (case.root / "notes.md").write_text("See data:hidden-trial#/x")
    (case.root / "escaped.json").write_text('{"ref": "data:hidden\\u002dtrial"}')
    (case.root / "encoded.html").write_text("<a data-ref='data&#58;hidden-trial'>")
    (case.root / "plot.png").write_bytes(b"\x89PNG\r\n\xff\xfe")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("word/document.xml", "<r>raw/hidden</r><r>_points.csv</r>")
    (case.root / "packed.docx").write_bytes(packed.getvalue())
    result = export_workspace(case.user("ann", ("reader", "workspace:study")), case.root, case.out, name="study", spec=case.spec)
    assert {"main.md", "docforge.pipeline.json"} <= set(result.files)
    assert not {"notes.md", "escaped.json", "encoded.html", "packed.docx", "plot.png"} & set(result.files)
    exported = _bytes(case.out)
    assert not [item for item in SECRETS if item in exported]
    listing = json.loads((case.out / "docforge-export.json").read_text())["withheld"]
    assert len(listing) == sum(result.withheld.values()) >= 8
    assert all(set(item) == {"id", "reason"} for item in listing)
    assert result.withheld["cannot-be-checked"] == 1


def test_protected_data_permission_includes_the_data(case) -> None:
    user = case.user("ann", ("reader", "*"), ("data-steward", "*"))
    result = export_workspace(user, case.root, case.out, spec=case.spec)
    assert "raw/hidden_points.csv" in result.files and b"987654.25" in _bytes(case.out)


def test_export_requires_read_on_that_resource_and_refuses_bad_destinations(case) -> None:
    user = case.user("ann", ("reader", "workspace:other"))
    with pytest.raises(AuthorizationError):
        export_workspace(user, case.root, case.out, name="study", spec=case.spec)
    assert not case.out.exists()
    with pytest.raises(ValueError, match="outside"):
        export_workspace(user, case.root, case.root / "copy", name="other", spec=case.spec)
    case.out.mkdir()
    with pytest.raises(FileExistsError):
        export_workspace(user, case.root, case.out, name="other", spec=case.spec)


def test_unreadable_registry_stops_the_export(case) -> None:
    (case.root / "docforge.data.json").write_text("{")
    with pytest.raises(ValueError):
        export_workspace(case.user("ann", ("reader", "*")), case.root, case.out, spec=case.spec)
    assert not case.out.exists()


@pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
def test_links_and_a_misplaced_access_store_never_leave(case, tmp_path: Path) -> None:
    (tmp_path / "elsewhere.txt").write_text("outside-marker-5e1")
    (case.root / "link.txt").symlink_to(tmp_path / "elsewhere.txt")
    (case.root / "linked").symlink_to(tmp_path)
    inner = case.root / "access"
    admin = authenticate(inner, init_access(inner, "boss"))
    user = authenticate(inner, add_user(admin, "ann", [("reader", "*")]))
    result = export_workspace(user, case.root, case.out, spec=case.spec)
    assert result.withheld["link"] == 2 and result.withheld["internal"] == 3
    assert b"outside-marker-5e1" not in _bytes(case.out) and b'"salt"' not in _bytes(case.out)


def test_release_export_withholds_files_that_name_protected_data(case) -> None:
    (case.release / "sidecar.json").write_text('{"uses": ["data:hidden-trial"]}')
    result = export_release(case.user("ann", ("reader", "release:v1")), case.release, case.root, case.out, name="v1", spec=case.spec)
    assert "main.html" in result.files and "sidecar.json" not in result.files
    assert not [item for item in SECRETS if item in _bytes(case.out)]


def test_share_reads_one_exact_release_until_it_expires_or_is_revoked(case, monkeypatch) -> None:
    owner = case.user("owner", ("releaser", "release:v1"))
    with pytest.raises(AuthorizationError):
        create_share(case.user("ann", ("reader", "*")), case.release, name="v1", ttl=60)
    key, token = create_share(owner, case.release, name="v1", ttl=60)
    assert token[21:] not in (case.access / "access.json").read_text()
    assert open_share(case.access, token).name == "v1"
    with pytest.raises(AuthenticationError):
        authenticate(case.access, token)  # a share is not a user
    result = export_share(case.access, token, case.release, case.root, case.out, spec=case.spec)
    assert "main.html" in result.files and not [item for item in SECRETS if item in _bytes(case.out)]
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: now + 61)
        with pytest.raises(AuthenticationError):
            open_share(case.access, token)
    page = case.release / "main.html"
    original = page.read_bytes()
    page.write_bytes(original + b" ")
    with pytest.raises(AuthorizationError, match="no longer"):
        export_share(case.access, token, case.release, case.root, case.out.with_name("again"), spec=case.spec)
    page.write_bytes(original)
    revoke_share(owner, key)
    with pytest.raises(AuthenticationError):
        open_share(case.access, token)
    _, token = create_share(owner, case.release, name="v1", ttl=60)
    disable_user(case.admin, "owner")
    with pytest.raises(AuthenticationError):  # the share does not outlive its owner's permission
        open_share(case.access, token)


def test_command_line_export(case, capsys, monkeypatch) -> None:
    monkeypatch.setenv("DOCFORGE_TOKEN", add_user(case.admin, "ann", [("reader", "*")]))
    assert main(["protected", "export", "--access-root", str(case.access), "--workspace", str(case.root),
                 "--name", "study", str(case.out)]) == 0
    assert json.loads(capsys.readouterr().out)["withheld"]["protected-data"] >= 1
