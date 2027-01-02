"""Portable release packages: determinism, disclosure limits and hostile archives."""

from __future__ import annotations

import io
import json
import shutil
import stat
import warnings
import zipfile
from pathlib import Path

import pytest

from docforge import package as package_module
from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.package import MANIFEST, PackageError, _archive, _json, _scan, create_package, open_package, verify_package


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("package") / "project"
    root.mkdir()
    with recorded_run(root, id="observe") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1}], key=["case"])
        run.write_table("private", "private.csv", [{"case": "s", "x": 9}], key=["case"])
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text('# Main\n\nValue {{df value data:points#row[case=a]/x}}.\n', encoding="utf-8")
    (root / "docforge.pipeline.json").write_text(json.dumps({
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html", "docx"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": ["data:points#row[case=a]/x"]}}}},
    }), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest())
    assert result.success, result.pipeline.report
    return root


@pytest.fixture
def project(built: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(built, tmp_path / "project"))


def _members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _redeclare(members: dict[str, bytes]) -> dict[str, bytes]:
    """Rewrite the package manifest as an attacker with the public format would."""
    record = json.loads(members[MANIFEST])
    record["members"] = {name: {"digest": package_module.digest_bytes(value), "size": len(value)}
                         for name, value in members.items() if name != MANIFEST}
    return {**members, MANIFEST: _json(record)}


def test_package_is_deterministic_portable_and_opens_away_from_the_workspace(project: Path, tmp_path: Path) -> None:
    first = create_package(project / "dist", tmp_path / "a.zip", receipts=["points.csv.receipt.json"], grants=["private"])
    second = create_package(project / "dist", tmp_path / "b.zip", receipts=["points.csv.receipt.json"], grants=["private"])
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()
    assert first == second and verify_package(tmp_path / "a.zip", expected=first.digest) == first
    assert {"release/main.html", "release/main.docx", "release/manifest.json", "inspection/main.html.json",
            "receipts/points.csv.receipt.json", "lock.json"} <= set(first.members)
    shutil.rmtree(project)
    open_package(tmp_path / "a.zip", tmp_path / "opened", expected=first.digest)
    assert (tmp_path / "opened/release/main.html").is_file()
    with pytest.raises(FileExistsError):
        open_package(tmp_path / "a.zip", tmp_path / "opened")


def test_lock_holds_only_records_the_release_exposes(project: Path, tmp_path: Path) -> None:
    create_package(project / "dist", tmp_path / "a.zip")
    members = _members(tmp_path / "a.zip")
    assert set(json.loads(members["lock.json"])["artifacts"]) == {"points"}
    assert all(b"data:private" not in value for value in members.values())


def test_private_records_and_machine_paths_are_refused(project: Path, tmp_path: Path) -> None:
    out = tmp_path / "a.zip"
    with pytest.raises(PackageError, match="private record data:private"):
        create_package(project / "dist", out, receipts=["private.csv.receipt.json"])
    receipt = json.loads((project / "points.csv.receipt.json").read_text(encoding="utf-8"))
    receipt["limitations"] = ["read from /home/someone/raw.csv"]
    (project / "leak.json").write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(PackageError, match="not a valid receipt|machine path"):
        create_package(project / "dist", out, receipts=["leak.json"], grants=["private"])
    with pytest.raises(PackageError, match="machine path"):
        _scan("release/page.html", b"<p>see /home/someone/raw.csv</p>")
    with pytest.raises(PackageError, match="machine path"):
        _scan("release/a.json", b'{"note": "C:\\\\work\\\\raw.csv"}')
    with pytest.raises(ValueError):
        create_package(project / "dist", out, receipts=["../outside.json"])
    assert not out.exists()


def test_changed_missing_extra_and_linked_release_files_are_refused(project: Path, tmp_path: Path) -> None:
    dist, out = project / "dist", tmp_path / "a.zip"
    out.write_bytes(b"earlier package")
    extra = dist / "notes.txt"
    extra.write_text("x", encoding="utf-8")
    with pytest.raises(PackageError, match="undeclared file 'notes.txt'"):
        create_package(dist, out, force=True)
    extra.unlink()
    page = (dist / "main.html").read_bytes()
    (dist / "main.html").write_bytes(page + b" ")
    with pytest.raises(PackageError, match="changed after publication"):
        create_package(dist, out, force=True)
    (dist / "main.html").unlink()
    with pytest.raises(PackageError, match="missing 'main.html'"):
        create_package(dist, out, force=True)
    (dist / "main.html").write_bytes(page)
    try:
        (dist / "link.txt").symlink_to(project / "main.md")
    except OSError:
        pass
    else:
        with pytest.raises(PackageError, match="link or special file"):
            create_package(dist, out, force=True)
        (dist / "link.txt").unlink()
    with pytest.raises(PackageError, match="outside the release"):
        create_package(dist, dist / "a.zip")
    with pytest.raises(FileExistsError):
        create_package(dist, out)
    assert out.read_bytes() == b"earlier package"


def test_lock_from_another_version_is_refused(project: Path, tmp_path: Path) -> None:
    lock = json.loads((project / "docforge.data.lock.json").read_text(encoding="utf-8"))
    with recorded_run(project, id="again") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 2}], key=["case"])
    write_lock(project, candidate_lock(project, read_registry(project)))
    assert lock != json.loads((project / "docforge.data.lock.json").read_text(encoding="utf-8"))
    with pytest.raises(PackageError, match="different versions of data:points"):
        create_package(project / "dist", tmp_path / "a.zip")


def test_tampered_missing_and_extra_members_are_detected(project: Path, tmp_path: Path) -> None:
    out, bad = tmp_path / "a.zip", tmp_path / "bad.zip"
    report = create_package(project / "dist", out)
    members = _members(out)
    page = "release/main.html"
    cases = [
        ({**members, page: members[page] + b" "}, "recorded digest"),
        ({name: value for name, value in members.items() if name != page}, "missing"),
        ({**members, "release/extra.txt": b"x"}, "undeclared member"),
        ({name: value for name, value in members.items() if name != MANIFEST}, "has no"),
        (_redeclare({**members, page: members[page] + b" "}), "changed after publication"),
        (_redeclare({**members, "other/extra.txt": b"x"}), "unexpected member"),
        (_redeclare({**members, "inspection/main.html.json": b"{}"}), "inspection data disagrees"),
    ]
    for content, message in cases:
        bad.write_bytes(_archive(content))
        with pytest.raises(PackageError, match=message):
            open_package(bad, tmp_path / "never")
    raw = bytearray(out.read_bytes())
    raw[len(raw) // 2] ^= 1
    for payload in (bytes(raw), out.read_bytes()[:-30], b"prefix" + out.read_bytes(), b"not a zip"):
        bad.write_bytes(payload)
        with pytest.raises(PackageError):
            verify_package(bad)
    with pytest.raises(PackageError, match="expected sha256"):
        verify_package(out, expected="sha256:" + "0" * 64)
    assert report.digest == verify_package(out).digest
    assert not (tmp_path / "never").exists()


@pytest.mark.parametrize("name", ["../evil.txt", "/evil.txt", "release/../../evil", "C:/evil", "a\\..\\evil", "a//b",
                                  "release/main.html ", "NUL.txt", "a:stream", "release/MAIN.html"])
def test_hostile_names_never_extract(project: Path, tmp_path: Path, name: str) -> None:
    out, bad = tmp_path / "a.zip", tmp_path / "bad.zip"
    create_package(project / "dist", out)
    bad.write_bytes(_archive(_redeclare({**_members(out), name: b"evil"})))
    with pytest.raises(PackageError, match="unsafe member name|duplicate member name"):
        open_package(bad, tmp_path / "nested/opened")
    assert not (tmp_path / "nested").exists() and not (tmp_path / "evil.txt").exists()


def _raw(*entries: tuple[zipfile.ZipInfo, bytes]) -> bytes:
    stream = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(stream, "w") as archive:
        warnings.simplefilter("ignore")
        for info, payload in entries:
            archive.writestr(info, payload)
    return stream.getvalue()


def _info(name: str, mode: int = stat.S_IFREG | 0o644, method: int = zipfile.ZIP_STORED) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.external_attr, info.compress_type, info.create_system = mode << 16, method, 3
    return info


def test_symlinks_duplicates_and_bombs_are_refused_before_content_is_used(tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "bad.zip"
    cases = [
        (_raw((_info("link", stat.S_IFLNK | 0o777), b"/etc/hosts")), "not a regular file"),
        (_raw((_info("one"), b"1"), (_info("one"), b"2")), "duplicate member name"),
        (_raw((_info("a"), b"1"), (_info("a/b"), b"2")), "both a file and a directory"),
        (_raw((_info("bomb", method=zipfile.ZIP_DEFLATED), b"0" * 5_000_000)), "compressed or encrypted"),
    ]
    for payload, message in cases:
        bad.write_bytes(payload)
        with pytest.raises(PackageError, match=message):
            verify_package(bad)
    monkeypatch.setattr(package_module, "MAX_BYTES", 1000)
    bad.write_bytes(_raw((_info("one"), b"1" * 600), (_info("two"), b"2" * 600)))
    with pytest.raises(PackageError, match="expands beyond"):
        verify_package(bad)
    monkeypatch.setattr(package_module, "MAX_MEMBERS", 1)
    with pytest.raises(PackageError, match="more than 1 members"):
        verify_package(bad)


def test_package_command_round_trip(project: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "release.zip"
    assert main(["package", "create", str(project / "dist"), "-o", str(out)]) == 0
    digest = json.loads(capsys.readouterr().out)["digest"]
    assert main(["package", "verify", str(out), "--digest", digest]) == 0
    assert main(["package", "open", str(out), "-o", str(tmp_path / "opened")]) == 0
    out.write_bytes(out.read_bytes()[:-1])
    capsys.readouterr()
    assert main(["package", "verify", str(out)]) == 2
    assert "error:" in capsys.readouterr().err


def test_random_damage_always_ends_in_a_package_error(project: Path, tmp_path: Path) -> None:
    """Rewritten digests, as an attacker would do, must not turn damage into a crash."""
    import random

    out, bad = tmp_path / "a.zip", tmp_path / "bad.zip"
    create_package(project / "dist", out)
    members, source = _members(out), random.Random(81)
    for name in sorted(members):
        for _ in range(8):
            payload = bytearray(members[name])
            for _ in range(3):
                payload[source.randrange(len(payload))] = source.randrange(256)
            content = {**members, name: bytes(payload)}
            if content == members:
                continue
            if name.startswith("release/") and name not in {"release/manifest.json", "release/checksums.sha256"}:
                content = _resign_release(content)
            bad.write_bytes(_archive(_redeclare(content) if name != MANIFEST else content))
            try:
                verify_package(bad)
            except PackageError:
                pass


def _resign_release(members: dict[str, bytes]) -> dict[str, bytes]:
    import hashlib

    manifest = json.loads(members["release/manifest.json"])
    for item in manifest["artifacts"]:
        payload = members["release/" + item["path"]]
        item.update(sha256=hashlib.sha256(payload).hexdigest(), size=len(payload))
    members = {**members, "release/manifest.json": json.dumps(manifest).encode()}
    lines = [f"{hashlib.sha256(value).hexdigest()}  {name[8:]}\n" for name, value in sorted(members.items())
             if name.startswith("release/") and name != "release/checksums.sha256"]
    return {**members, "release/checksums.sha256": "".join(lines).encode()}
