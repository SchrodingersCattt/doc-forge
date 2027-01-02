"""One portable file for a published release: outputs, manifest, receipts, lock and inspection data.

The package is an uncompressed ZIP with sorted members, fixed timestamps and
fixed attributes, so the same release gives the same bytes on every platform.
Reading one never trusts it: entry names, types and sizes are checked before
any content is read, every digest is recomputed, and the archive must equal
the canonical encoding of its own members.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .contracts import Receipt, ResourceRef, digest_bytes, parse_digest, portable_path, validate_id
from .data import DEFAULT_LOCK
from .data.lock import _parse_lock
from .html.metadata import absolute_path_problems, is_path_text
from .pipeline.models import confined_path
from .publish import publish_file, staged_output


PACKAGE_SCHEMA = "docforge.package.v1"
MANIFEST = "docforge-package.json"
RELEASE_SCHEMA = "docforge.pipeline.manifest.v1"
MAX_MEMBERS = 10_000
MAX_BYTES = 1 << 30
_MAX_TEXT = 64 << 20
_OOXML = (".docx", ".docm", ".pptx", ".xlsx")
_TEXT = (".html", ".htm", ".txt", ".sha256", ".svg", ".md", ".tex", ".csv", ".tsv", ".xml", ".json")
_BASE64 = re.compile(r"data:[\w.+/-]+;base64,[A-Za-z0-9+/=\s]+")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.IGNORECASE)


class PackageError(ValueError):
    """A release that cannot be packaged, or a package that cannot be trusted."""


@dataclass(frozen=True)
class PackageReport:
    """What a verified package holds. ``unscanned`` lists binary members not searched for machine paths."""

    digest: str
    run_id: str
    members: tuple[str, ...]
    size: int
    unscanned: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"schema": PACKAGE_SCHEMA, "digest": self.digest, "run_id": self.run_id, "size": self.size,
                "members": list(self.members), "unscanned": list(self.unscanned)}


def _json(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _load(payload: bytes, name: str) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len({key for key, _ in pairs}) != len(pairs):
            raise PackageError(f"{name} repeats a JSON member")
        return dict(pairs)

    try:
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
    except PackageError:
        raise
    except (ValueError, RecursionError) as error:
        raise PackageError(f"{name} is not valid UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise PackageError(f"{name} must contain a JSON object")
    return value


def _member_name(name: str) -> str:
    """Accept only names that mean the same file below any directory on every platform."""

    parts = name.split("/")
    if (not name or "\\" in name or ":" in name or any(ord(char) < 32 or char in '<>"|?*' for char in name)
            or any(part in {"", ".", ".."} or part[-1] in ". " or _RESERVED.match(part) for part in parts)):
        raise PackageError(f"unsafe member name {name!r}")
    return name


def _check_names(names: Iterable[str]) -> None:
    seen: set[str] = set()
    parents: set[str] = set()
    for name in names:
        folded = _member_name(name).casefold()
        if folded in seen:
            raise PackageError(f"duplicate member name {name!r}")
        seen.add(folded)
        pieces = folded.split("/")
        parents.update("/".join(pieces[:end]) for end in range(1, len(pieces)))
    if clash := sorted(seen & parents):
        raise PackageError(f"member {clash[0]!r} is both a file and a directory")


# --- disclosure checks ------------------------------------------------------

def _has_path(text: str) -> bool:
    # Leading space: search for embedded machine paths without treating every
    # text that starts with a slash as one.
    return is_path_text(" " + _BASE64.sub("", text))


def _scan(name: str, payload: bytes) -> bool:
    """Refuse a machine path in a readable member; return whether the member was readable."""

    suffix = Path(name).suffix.lower()
    if suffix == ".json":
        if problems := absolute_path_problems(_load(payload, name)):
            raise PackageError(f"{name} contains a machine path at {problems[0]}")
    elif suffix in _TEXT:
        if _has_path(payload.decode("utf-8", errors="replace")):
            raise PackageError(f"{name} contains a machine path")
    elif suffix in _OOXML:
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                total = 0
                for info in archive.infolist():
                    if info.filename.lower().endswith((".xml", ".rels")):
                        total += info.file_size
                        if total > _MAX_TEXT:
                            raise PackageError(f"{name} holds more than {_MAX_TEXT} bytes of XML")
                        if _has_path(archive.read(info).decode("utf-8", errors="replace")):
                            raise PackageError(f"{name} contains a machine path in {info.filename}")
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, EOFError, OSError) as error:
            raise PackageError(f"{name} is not a readable Office package") from error
    else:
        return False
    return True


def _data_refs(value: Any) -> Iterable[ResourceRef]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from _data_refs(key)
            yield from _data_refs(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _data_refs(item)
    elif isinstance(value, str) and value.startswith("data:"):
        try:
            yield ResourceRef.parse(value)
        except ValueError:
            return


def _inspection(payload: bytes, name: str) -> dict[str, Any] | None:
    from lxml import html

    from .html import check_html_contract

    try:
        nodes = html.document_fromstring(payload).xpath('//script[@id="df-metadata"]')
    except (ValueError, html.etree.ParserError) as error:
        raise PackageError(f"{name} is not readable HTML") from error
    if not nodes:
        return None
    report = check_html_contract(payload)
    if not report.ok:
        raise PackageError(f"{name} failed the HTML inspection contract")
    return _load((nodes[0].text or "").encode("utf-8"), f"inspection data of {name}")


def _release_members(read: Mapping[str, bytes]) -> dict[str, Any]:
    """Check release files against their own manifest and checksum list."""

    for name in ("manifest.json", "checksums.sha256"):
        if name not in read:
            raise PackageError(f"the release has no {name}")
    manifest = _load(read["manifest.json"], "manifest.json")
    if manifest.get("schema") != RELEASE_SCHEMA or manifest.get("status") != "pass":
        raise PackageError("only a passing docforge release can be packaged")
    listed: dict[str, str] = {}
    for line in read["checksums.sha256"].decode("utf-8", errors="replace").splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or name in listed:
            raise PackageError("checksums.sha256 is malformed")
        listed[name] = digest
    present = set(read) - {"checksums.sha256"}
    if missing := sorted(set(listed) - present):
        raise PackageError(f"the release is missing {missing[0]!r}")
    if extra := sorted(present - set(listed)):
        raise PackageError(f"the release holds an undeclared file {extra[0]!r}")
    for name, digest in listed.items():
        if hashlib.sha256(read[name]).hexdigest() != digest:
            raise PackageError(f"the release file {name!r} was changed after publication")
    declared = {"manifest.json", "report.txt"}
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise PackageError("the release manifest has no artifact list")
    for item in artifacts:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or path not in read:
            raise PackageError(f"the release is missing artifact {path!r}")
        if item.get("sha256") != listed.get(path) or item.get("size") != len(read[path]):
            raise PackageError(f"artifact {path!r} disagrees with the release manifest")
        declared.add(path)
    if undeclared := sorted(present - declared):
        raise PackageError(f"the release manifest does not declare {undeclared[0]!r}")
    return manifest


def _checked(members: Mapping[str, bytes], grants: Iterable[str]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Validate everything except the package manifest; shared by creation and verification."""

    release = {name[8:]: value for name, value in members.items() if name.startswith("release/")}
    manifest = _release_members(release)
    inspected: dict[str, dict[str, Any]] = {}
    for name, payload in release.items():
        if name.lower().endswith((".html", ".htm")) and (found := _inspection(payload, name)) is not None:
            inspected[f"inspection/{name}.json"] = found
    shipped = {name: _load(value, name) for name, value in members.items() if name.startswith("inspection/")}
    if shipped != inspected:
        raise PackageError("inspection data disagrees with the released HTML")
    allowed = set(grants)
    versions: dict[str, set[str]] = {}
    for ref in _data_refs(list(inspected.values())):
        allowed.add(ref.id)
    receipts = {name: _load(value, name) for name, value in members.items() if name.startswith("receipts/")}
    for name, value in receipts.items():
        try:
            Receipt.from_dict(value)
        except (KeyError, TypeError, ValueError) as error:
            raise PackageError(f"{name} is not a valid receipt") from error
    for name, value in {"release/manifest.json": manifest, **receipts}.items():
        for ref in _data_refs(value):
            if ref.id not in allowed:
                raise PackageError(f"{name} names private record data:{ref.id}; grant it explicitly or publish without it")
    for ref in _data_refs([manifest, *inspected.values()]):
        if ref.version:
            versions.setdefault(ref.id, set()).add(ref.version)
    if "lock.json" in members:
        try:
            entries = _parse_lock(members["lock.json"], "lock.json").entries
        except (KeyError, TypeError, ValueError) as error:
            raise PackageError("lock.json is not a valid data lock") from error
        for entry in entries:
            id = entry.id
            if id not in allowed:
                raise PackageError(f"lock.json names private record data:{id}")
            if versions.get(id, {entry.version}) != {entry.version}:
                raise PackageError(f"lock.json and the release use different versions of data:{id}")
    for name in members:
        if not (name == "lock.json" or name.startswith(("release/", "inspection/", "receipts/"))):
            raise PackageError(f"unexpected member {name!r}")
    unscanned = tuple(name for name in sorted(members) if not _scan(name, members[name]))
    return manifest, unscanned


# --- canonical archive ------------------------------------------------------

def _archive(members: Mapping[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as archive:
        for name in sorted(members):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, members[name])
    return stream.getvalue()


def _manifest(members: Mapping[str, bytes], release: Mapping[str, Any], grants: Iterable[str],
              unscanned: Iterable[str]) -> dict[str, Any]:
    return {
        "schema": PACKAGE_SCHEMA, "run_id": release.get("run_id"), "grants": sorted(set(grants)),
        "unscanned": list(unscanned),
        "members": {name: {"digest": digest_bytes(value), "size": len(value)} for name, value in members.items()},
    }


def _bounded(path: Path, name: str, used: int) -> bytes:
    with path.open("rb") as stream:
        payload = stream.read(MAX_BYTES - used + 1)
    if len(payload) + used > MAX_BYTES:
        raise PackageError(f"{name}: the package would exceed {MAX_BYTES} bytes")
    return payload


def create_package(
    release: str | os.PathLike[str], output: str | os.PathLike[str], *,
    workspace: str | os.PathLike[str] | None = None, lock: str | os.PathLike[str] | None = None,
    receipts: Iterable[str] = (), grants: Iterable[str] = (), force: bool = False,
) -> PackageReport:
    """Package the published directory *release* and verify the bytes before they replace *output*.

    *receipts* are workspace-relative receipt files. The data lock (the
    default one when it exists) is reduced to records that the released
    inspection data or *grants* already name. ``grants`` are data ids.
    """

    root = Path(release)
    if root.is_symlink() or not root.is_dir():
        raise PackageError("the release must be a published directory")
    resolved = root.resolve()
    destination = Path(output)
    if destination.parent.resolve().is_relative_to(resolved):
        raise PackageError("the package must be written outside the release directory")
    base = Path(workspace) if workspace is not None else resolved.parent
    granted = sorted({validate_id(item.removeprefix("data:"), label="granted data id") for item in grants})
    members: dict[str, bytes] = {}
    used = 0
    for path in sorted(resolved.rglob("*")):
        name = path.relative_to(resolved).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise PackageError(f"the release holds a link or special file: {name!r}")
        if path.is_file():
            members[f"release/{name}"] = _bounded(path, name, used)
            used += len(members[f"release/{name}"])
    _check_names(members)
    for name in [item for item in members if item.lower().endswith((".html", ".htm"))]:
        if (found := _inspection(members[name], name)) is not None:
            members[f"inspection/{name[8:]}.json"] = _json(found)
    for item in receipts:
        name = portable_path(item, label="receipt path")
        members[f"receipts/{name}"] = _bounded(confined_path(base, name, allow_missing=False), name, used)
        used += len(members[f"receipts/{name}"])
    lock_name = portable_path(lock if lock is not None else DEFAULT_LOCK, label="lock path")
    lock_path = confined_path(base, lock_name)
    if lock is not None or lock_path.is_file():
        full = _load(lock_path.read_bytes(), "data lock")
        if not isinstance(full.get("artifacts"), dict):
            raise PackageError("the data lock has no artifacts mapping")
        allowed = set(granted)
        for name, payload in members.items():
            if name.startswith("inspection/"):
                allowed.update(ref.id for ref in _data_refs(_load(payload, name)))
        full["artifacts"] = {id: value for id, value in full["artifacts"].items() if id in allowed}
        if full["artifacts"]:
            members["lock.json"] = _json(full)
    _check_names(members)
    manifest, unscanned = _checked(members, granted)
    members[MANIFEST] = _json(_manifest(members, manifest, granted, unscanned))
    with staged_output(destination) as staged:
        staged.write_bytes(_archive(members))
        result: list[PackageReport] = []
        publish_file(staged, destination, overwrite=force, verify=lambda path: result.append(verify_package(path)))
    return result[0]


def _read_members(path: Path, expected: str | None) -> tuple[dict[str, bytes], str, int]:
    if not path.is_file():
        raise FileNotFoundError(f"no package file: {path.name}")
    with path.open("rb") as stream:
        # Headers of MAX_MEMBERS entries fit in the allowance; names are checked below.
        payload = stream.read(MAX_BYTES + (16 << 20) + 1)
    if len(payload) > MAX_BYTES + (16 << 20):
        raise PackageError("the package file is too large")
    digest = digest_bytes(payload)
    if expected is not None and digest != expected:
        raise PackageError(f"the package digest is {digest}, expected {expected}")
    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_MEMBERS:
                raise PackageError(f"the package has more than {MAX_MEMBERS} members")
            # ``orig_filename`` keeps what ``filename`` silently truncates at a null byte.
            _check_names(info.orig_filename for info in infos)
            total = 0
            for info in infos:
                mode = info.external_attr >> 16
                if info.is_dir() or not stat.S_ISREG(mode):
                    raise PackageError(f"member {info.filename!r} is not a regular file")
                if info.flag_bits & 0x1 or info.compress_type != zipfile.ZIP_STORED or info.file_size != info.compress_size:
                    raise PackageError(f"member {info.filename!r} is compressed or encrypted; packages store plain members")
                total += info.file_size
                if total > MAX_BYTES:
                    raise PackageError(f"the package expands beyond {MAX_BYTES} bytes")
            for info in infos:
                members[info.filename] = archive.read(info)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as error:
        raise PackageError(f"the package is not a readable ZIP: {error}") from error
    if _archive(members) != payload:
        raise PackageError("the archive is not in canonical form; it holds hidden or reordered content")
    return members, digest, len(payload)


def _verified(path: str | os.PathLike[str], expected: str | None) -> tuple[dict[str, bytes], PackageReport]:
    if expected is not None:
        parse_digest(expected, label="expected package digest")
    members, digest, size = _read_members(Path(path), expected)
    if MANIFEST not in members:
        raise PackageError(f"the package has no {MANIFEST}")
    content = {name: value for name, value in members.items() if name != MANIFEST}
    declared = _load(members[MANIFEST], MANIFEST)
    if declared.get("schema") != PACKAGE_SCHEMA or not isinstance(declared.get("members"), dict):
        raise PackageError(f"{MANIFEST} is not a {PACKAGE_SCHEMA} manifest")
    if missing := sorted(set(declared["members"]) - set(content)):
        raise PackageError(f"the package is missing {missing[0]!r}")
    if extra := sorted(set(content) - set(declared["members"])):
        raise PackageError(f"the package holds an undeclared member {extra[0]!r}")
    for name, value in content.items():
        if declared["members"][name] != {"digest": digest_bytes(value), "size": len(value)}:
            raise PackageError(f"member {name!r} does not match its recorded digest")
    grants = declared.get("grants")
    if not isinstance(grants, list) or not all(isinstance(item, str) for item in grants):
        raise PackageError(f"{MANIFEST} needs a list of grants")
    release, unscanned = _checked(content, grants)
    if declared != _manifest(content, release, grants, unscanned):
        raise PackageError(f"{MANIFEST} disagrees with the packaged release")
    return members, PackageReport(digest, str(release.get("run_id", "")), tuple(sorted(content)), size, unscanned)


def verify_package(path: str | os.PathLike[str], *, expected: str | None = None) -> PackageReport:
    """Check every member; with *expected*, also that this is the package its sender named.

    Internal digests find damage and careless edits. Somebody who rewrites
    the whole package can rewrite them too, so compare *expected* with a
    digest received separately to establish identity.
    """

    return _verified(path, expected)[1]


def open_package(path: str | os.PathLike[str], output: str | os.PathLike[str], *,
                 expected: str | None = None) -> PackageReport:
    """Verify a package, then extract the verified bytes to the new directory *output*."""

    destination = Path(output)
    if os.path.lexists(destination):
        raise FileExistsError(f"the output directory already exists: {destination}")
    members, report = _verified(path, expected)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=f".{destination.name}.", suffix=".partial", dir=destination.parent))
    try:
        for name, payload in members.items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        if os.path.lexists(destination):
            raise FileExistsError(f"the output directory already exists: {destination}")
        os.rename(staged, destination)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    return report


__all__ = ["PACKAGE_SCHEMA", "PackageError", "PackageReport", "create_package", "open_package", "verify_package"]
