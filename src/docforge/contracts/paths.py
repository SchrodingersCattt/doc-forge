"""Path rules shared by the contract records.

Records written by these contracts are read on other machines, so they store
workspace-relative POSIX-style paths only.  The checks here behave the same
on every platform: a Windows drive path is recognized on Linux and a POSIX
root path is recognized on Windows.
"""

from __future__ import annotations

import os
import re
from typing import Any

from ..pipeline.models import _portable_path


ABSOLUTE_PATH_PLACEHOLDER = "<absolute-path>"

# POSIX root, UNC share, or Windows drive followed by a separator.
_ABSOLUTE_RE = re.compile(r"(?:/|\\\\|[A-Za-z]:[\\/])")


def is_absolute_path(text: object) -> bool:
    """Return True when *text* starts the way an absolute path starts.

    This is a prefix test on the whole string, nothing more.  It is true for
    a string that begins with ``/`` (POSIX root), with two backslashes (UNC
    share) or with a drive letter, a colon and a separator.

    It therefore also matches text that is not a path: ``/``, ``/regex/``, a
    JSON pointer such as ``/rows/3``, a LaTeX row terminator.  And it misses
    paths spelled another way: a ``file://`` URL, ``~/x``, a rooted Windows
    path without a drive (``\\Users\\x``), a path after leading whitespace,
    and a path inside a longer sentence.
    """

    return isinstance(text, str) and _ABSOLUTE_RE.match(text) is not None


def portable_path(value: str | os.PathLike[str], *, label: str = "path") -> str:
    """Return *value* as a normalized workspace-relative POSIX path.

    Backslashes become ``/`` and ``.``/``..`` segments are resolved.  An
    absolute path, an empty path, or one that climbs above its root raises
    ``ValueError`` naming *label*.  This is the rule ``ArtifactRef.path`` and
    ``confined_path`` already apply.
    """

    return _portable_path(value, label=label)


def absolute_path_locations(value: Any, *, path: str = "$") -> tuple[str, ...]:
    """Return the JSON paths of every string in *value* that is an absolute path.

    Object keys are checked as well as values.  *value* is expected to be
    JSON data (``dict``, ``list``/``tuple`` and scalars).
    """

    found: list[str] = []
    if isinstance(value, str):
        if is_absolute_path(value):
            found.append(path)
    elif isinstance(value, dict):
        for key, item in value.items():
            if is_absolute_path(key):
                found.append(f"{path} (key)")
            found.extend(absolute_path_locations(item, path=f"{path}.{key}"))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found.extend(absolute_path_locations(item, path=f"{path}[{index}]"))
    return tuple(found)


__all__ = ["ABSOLUTE_PATH_PLACEHOLDER", "absolute_path_locations", "is_absolute_path", "portable_path"]
