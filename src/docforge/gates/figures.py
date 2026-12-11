"""Check that a figure manifest still matches the exported bytes."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from ..pipeline.models import confined_path, sha256_file


def _is_absolute(raw: str) -> bool:
    posix = raw.replace("\\", "/")
    return PurePosixPath(posix).is_absolute() or bool(re.match(r"^[A-Za-z]:", posix))


def check_figure_freshness(manifest: dict[str, Any], root: Path) -> list[str]:
    """Return one issue per manifest entry that does not match its file.

    Each entry is ``{"path": <root-relative path>, "sha256": <hex digest>}``.
    Absolute paths and paths that resolve outside *root* (``..`` or a link
    pointing elsewhere) are rejected.  Digests compare case-insensitively.
    """

    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, list):
        return ["manifest files must be a list"]
    issues: list[str] = []
    for item in files:
        if not isinstance(item, dict):
            issues.append("manifest entry must be an object")
            continue
        rel = item.get("path")
        if not isinstance(rel, str) or not rel.strip():
            issues.append("manifest entry has no path")
            continue
        if _is_absolute(rel):
            issues.append(f"absolute path not allowed: {rel}")
            continue
        try:
            path = confined_path(root, rel, reject_symlink=False)
        except ValueError:
            issues.append(f"path escapes root: {rel}")
            continue
        expect = item.get("sha256")
        has_digest = isinstance(expect, str) and bool(expect.strip())
        if not has_digest:
            issues.append(f"missing sha256 for {rel}")
        if not path.is_file():
            issues.append(f"missing {rel}")
            continue
        if has_digest and sha256_file(path) != expect.strip().lower():
            issues.append(f"stale {rel}")
    return issues
