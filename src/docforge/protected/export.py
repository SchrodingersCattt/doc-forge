"""Export and sharing filtered by what the requesting user may read.

A file that is protected data, mentions protected data the user may not
inspect, or cannot be checked for such mentions is left out.  The export
lists each omission under an opaque label and a reason, never a name.
"""

from __future__ import annotations

import html
import io
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import unquote

from ..contracts import digest_bytes, digest_json
from ..pipeline.models import PipelineSpec, _is_link_or_junction
from ._store import locked, write_json
from .access import (
    AuthenticationError, AuthorizationError, Principal, _append, _root, authorize, change_store, check_token, holds,
    new_token, read_store, require,
)

EXPORT_SCHEMA = "docforge.protected.export.v1"
EXPORT_FILE = "docforge-export.json"
_SKIPPED = {".git", "__pycache__", ".docforge"}
_MAX_MEMBER = 64 * 1024 * 1024


@dataclass(frozen=True)
class ProtectedData:
    """The registered data ids of a workspace, their files and the unregistered raw files behind them."""

    artifacts: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    other_paths: frozenset[str] = frozenset()
    index_paths: frozenset[str] = frozenset()
    public_ids: frozenset[str] = frozenset()


def protected_data(workspace: Path | str, spec: PipelineSpec | None = None) -> ProtectedData:
    """Read the data registry; an unreadable registry raises, so nothing is exported by guesswork."""

    from ..data import load_registry
    from ..workspace.inputs import declared_scientific_paths
    from ..workspace.policy import ScientificPolicy

    root = Path(workspace).resolve()
    settings = ScientificPolicy.from_spec(spec) if spec is not None and "scientific" in spec.policy else None
    registry_path = settings.registry if settings else "docforge.data.json"
    lock_path = settings.lock if settings else "docforge.data.lock.json"
    if not (root / registry_path).is_file():
        if settings is not None:
            raise ValueError("the declared data registry is missing; the export cannot tell which files are protected")
        return ProtectedData()
    registry = load_registry(root, registry_path)
    artifacts = {item.id: tuple(path for path in (item.path, item.receipt) if path) for item in registry.artifacts}
    known = {path for paths in artifacts.values() for path in paths}
    declared = declared_scientific_paths(root, settings or ScientificPolicy(registry_path, lock_path, None, None, {}))
    public = {ref.split(":", 1)[1].split("#")[0].split("/")[0] for target in (settings.targets.values() if settings else ())
              for ref in target.public_evidence if ref.startswith("data:")}
    return ProtectedData(artifacts, frozenset(declared - known), frozenset({registry_path, lock_path}), frozenset(public))


def _forms(payload: bytes) -> tuple[str, ...] | None:
    """Decoded spellings of a text file, or ``None`` when the bytes are not text."""

    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\x00" in text:
        return None
    escaped = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)), text)
    # Word splits one phrase over several runs, so tags are also read as absent.
    untagged = html.unescape(re.sub(r"<[^<>]*>", "", text))
    return text, html.unescape(text), unquote(text), escaped.replace("\\/", "/"), untagged


def _mentions(payload: bytes, needles: re.Pattern[str], depth: int = 0) -> bool | None:
    """Whether the payload names a withheld resource; ``None`` when that cannot be determined."""

    if payload[:2] == b"PK" and depth == 0:
        verdict: bool | None = False
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                for member in archive.infolist():
                    if member.file_size > _MAX_MEMBER:
                        return None
                    found = True if needles.search(member.filename) else _mentions(archive.read(member), needles, 1)
                    if found:
                        return True
                    verdict = None if found is None else verdict
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError):
            return None
        return verdict
    forms = _forms(payload)
    return None if forms is None else any(needles.search(text) for text in forms)


def _needles(ids: set[str], paths: set[str]) -> re.Pattern[str]:
    words = [rf"(?:data|dataset):{re.escape(item)}(?![A-Za-z0-9_-])" for item in ids]
    words += [rf"[\"']{re.escape(item)}[\"']" for item in ids]
    words += [re.escape(item) for path in paths for item in {path, path.rsplit("/", 1)[-1]}]
    return re.compile("|".join(words) or r"(?!)", re.IGNORECASE)


@dataclass(frozen=True)
class ExportResult:
    path: Path
    files: tuple[str, ...]
    withheld: Mapping[str, int]


def _tree(source: Path) -> dict[str, bytes | None]:
    """Regular files under *source*; ``None`` marks a link, which is never followed."""

    found: dict[str, bytes | None] = {}
    for folder, names, files in os.walk(source, followlinks=False):
        here = Path(folder)
        for name in list(names):
            if name in _SKIPPED:
                names.remove(name)
            elif _is_link_or_junction(here / name):
                names.remove(name)
                found[(here / name).relative_to(source).as_posix()] = None
        for name in files:
            path = here / name
            regular = path.is_file() and not _is_link_or_junction(path)
            found[path.relative_to(source).as_posix()] = path.read_bytes() if regular else None
    return found


def tree_digest(release: Path | str) -> str:
    """Identity of a published directory: every relative path and its bytes."""

    return digest_json({name: None if data is None else digest_bytes(data) for name, data in _tree(Path(release)).items()})


def _write_export(
    files: Mapping[str, bytes | None], destination: Path, kind: str, name: str, needles: re.Pattern[str],
    protected_paths: set[str], *, unverifiable_ok: bool, excluded: set[str], restricted: bool,
) -> ExportResult:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("the export destination already exists")
    kept: dict[str, bytes] = {}
    withheld: dict[str, int] = {}
    for path, payload in sorted(files.items()):
        if payload is None:
            reason = "link"
        elif path in excluded:
            reason = "internal"
        elif path.casefold() in protected_paths:
            reason = "protected-data"
        else:
            named = needles.search(path) is not None or _mentions(payload, needles)
            # Opaque bytes (a raster, a PDF) may show protected values.
            reason = "mentions-protected-data" if named else (
                "cannot-be-checked" if named is None and restricted and not unverifiable_ok else "")
        if reason:
            withheld[reason] = withheld.get(reason, 0) + 1
        else:
            kept[path] = payload or b""
    listing, number = [], 0
    for reason in sorted(withheld):
        for _ in range(withheld[reason]):
            number += 1
            listing.append({"id": f"withheld-{number}", "reason": reason})
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".docforge-export-", dir=destination.parent))
    try:
        for path, payload in kept.items():
            output = stage / "files" / path
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(payload)
        write_json(stage / EXPORT_FILE, {
            "schema": EXPORT_SCHEMA, "kind": kind, "name": name,
            "files": {path: digest_bytes(payload) for path, payload in kept.items()}, "withheld": listing,
        })
        os.replace(stage, destination)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return ExportResult(destination, tuple(kept), withheld)


def _withheld(data: ProtectedData, allowed: Any, *, release: bool) -> tuple[re.Pattern[str], set[str], bool]:
    hidden = {id for id in data.artifacts if not (release and id in data.public_ids) and not allowed(id)}
    everything = allowed("*") if (hidden or data.other_paths) else True
    paths = {path for id in hidden for path in data.artifacts[id]}
    if not everything:
        paths |= data.other_paths
    if hidden:
        paths |= data.index_paths
    return _needles(hidden, paths), {path.casefold() for path in paths}, bool(hidden) or not everything


def _outside(destination: Path, source: Path) -> None:
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError("the export destination must be outside the exported directory")


def export_workspace(
    principal: Principal, workspace: Path | str, destination: Path | str, *, name: str = "workspace",
    spec: PipelineSpec | None = None,
) -> ExportResult:
    """Copy the files of *workspace* that *principal* may read into a new directory."""

    require(principal, "read", f"workspace:{name}")
    source, destination = Path(workspace).resolve(), Path(destination)
    _outside(destination, source)
    data = protected_data(source, spec)
    needles, paths, restricted = _withheld(
        data, lambda id: bool(authorize(principal, "protected-data", "*" if id == "*" else f"data:{id}")), release=False)
    files = _tree(source)
    # The access store may live under the workspace by mistake; it never leaves with an export.
    store = principal.root.relative_to(source).as_posix() + "/" if principal.root.is_relative_to(source) else None
    internal = {path for path in files if store is not None and (store == "./" or path.startswith(store))}
    return _write_export(files, destination, "workspace", name, needles, paths, unverifiable_ok=False, excluded=internal,
                         restricted=restricted)


def _export_release(
    release: Path, workspace: Path, destination: Path, name: str, spec: PipelineSpec | None, allowed: Any,
    files: Mapping[str, bytes | None],
) -> ExportResult:
    _outside(destination, release)
    if "manifest.json" not in files:
        raise ValueError("the directory is not a published release")
    needles, paths, restricted = _withheld(protected_data(workspace, spec), allowed, release=True)
    return _write_export(files, destination, "release", name, needles, paths, unverifiable_ok=True, excluded=set(),
                         restricted=restricted)


def export_release(
    principal: Principal, release: Path | str, workspace: Path | str, destination: Path | str, *, name: str = "release",
    spec: PipelineSpec | None = None,
) -> ExportResult:
    """Copy a published release; files naming data that is neither public evidence nor permitted are withheld."""

    require(principal, "read", f"release:{name}")
    release = Path(release)
    return _export_release(release, Path(workspace), Path(destination), name, spec, lambda id: bool(
        authorize(principal, "protected-data", "*" if id == "*" else f"data:{id}")), _tree(release))


@dataclass(frozen=True)
class Share:
    key: str
    name: str
    release: str
    expires: int


def create_share(principal: Principal, release: Path | str, *, name: str, ttl: int) -> tuple[str, str]:
    """Create a bearer link for one exact published release; return ``(share key, token shown once)``."""

    if not isinstance(ttl, int) or ttl <= 0:
        raise ValueError("a share needs a positive lifetime")
    if not (Path(release) / "manifest.json").is_file():
        raise ValueError("the directory is not a published release")
    digest = tree_digest(release)

    def change(store: dict[str, Any]) -> tuple[str, str]:
        token, record = new_token("dfs", ttl)
        store["shares"][record["key"]] = {**record, "name": name, "release": digest, "owner": principal.id}
        return record["key"], token

    return change_store(principal, "release", f"release:{name}", "share-create", change)


def revoke_share(principal: Principal, key: str) -> None:
    share = read_store(principal.root)["shares"].get(key)
    if share is None:
        raise ValueError("unknown share")

    def change(store: dict[str, Any]) -> None:
        store["shares"][key]["revoked"] = True

    change_store(principal, "release", f"release:{share['name']}", "share-revoke", change)


def open_share(root: Path | str, token: str) -> Share:
    """Return the share of a live token; it grants reading one named release and nothing else."""

    store = read_store(_root(root))
    record = check_token(token, "dfs", store["shares"])
    if not holds(store, record["owner"], "release", f"release:{record['name']}"):
        raise AuthenticationError("invalid token")
    return Share(record["key"], record["name"], record["release"], record["expires"])


def export_share(
    root: Path | str, token: str, release: Path | str, workspace: Path | str, destination: Path | str, *,
    spec: PipelineSpec | None = None,
) -> ExportResult:
    """Export the shared release with no protected-data permission; refuse a release that has changed since."""

    share = open_share(root, token)
    files = _tree(Path(release))
    current = digest_json({name: None if data is None else digest_bytes(data) for name, data in files.items()})
    if current != share.release:
        raise AuthorizationError("the shared release is no longer the published one")
    if time.time() >= share.expires:
        raise AuthenticationError("invalid token")
    _log_share(_root(root), share)
    return _export_release(Path(release), Path(workspace), Path(destination), share.name, spec, lambda id: False, files)


def _log_share(root: Path, share: Share) -> None:
    with locked(root):
        _append(root, {"event": "share-open", "principal": f"share:{share.key}", "permission": "read",
                       "resource": f"release:{share.name}", "allowed": True, "reason": "live share token"})


__all__ = [
    "ExportResult", "ProtectedData", "Share", "create_share", "export_release", "export_share", "export_workspace",
    "open_share", "protected_data", "revoke_share", "tree_digest",
]
