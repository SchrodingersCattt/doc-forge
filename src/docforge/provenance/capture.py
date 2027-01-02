"""Observe successful Python file opens during a single-threaded analysis."""
from __future__ import annotations

import builtins
import io
import os
import pathlib
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Lock, get_ident
from typing import Iterator
from unittest.mock import patch

_active = Lock()


def _digest(path: Path) -> str:
    h = sha256()
    with io.FileIO(path, "r") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@contextmanager
def capture_files(root: Path, script: Path) -> Iterator[dict]:
    """Populate a receipt on normal exit. Close all handles inside the block."""
    root = root.resolve(strict=True)
    actor = {"name": script.name, "sha256": _digest(script)}
    owner = get_ident()
    reads: dict[str, str] = {}
    writes: set[str] = set()
    receipt: dict = {}

    def observe(opener):
        def tracked(file, mode="r", *args, **kwargs):
            if (get_ident() != owner or isinstance(file, int)
                    or kwargs.get("opener") is not None or len(args) >= 6):
                return opener(file, mode, *args, **kwargs)
            path = Path(os.fsdecode(file)).resolve()
            if not path.is_relative_to(root):
                return opener(file, mode, *args, **kwargs)
            key = path.relative_to(root).as_posix()
            read = "r" in mode or "+" in mode or "a" in mode
            write = any(c in mode for c in "wax+")
            before = None
            if read and key not in writes and path.is_file() and "w" not in mode:
                before = _digest(path)
                if reads.get(key, before) != before:
                    raise ValueError(f"Input changed during capture: {key}")
            stream = opener(file, mode, *args, **kwargs)
            if before is not None:
                reads[key] = before
            if write:
                writes.add(key)
            return stream
        return tracked

    if not _active.acquire(blocking=False):
        raise RuntimeError("File capture already active")
    try:
        with ExitStack() as stack:
            # Python 3.10 pathlib keeps its own reference to io.open.
            accessor = getattr(pathlib, "_NormalAccessor", None)
            if accessor is not None and hasattr(accessor, "open"):
                stack.enter_context(patch.object(accessor, "open", staticmethod(observe(io.open))))
            stack.enter_context(patch.object(builtins, "open", observe(builtins.open)))
            stack.enter_context(patch.object(io, "open", observe(io.open)))
            yield receipt
        for key in reads.keys() | writes:
            path = (root / key).resolve(strict=True)
            if path != root / key or not path.is_file():
                raise ValueError(f"File replaced or redirected: {key}")
            if key not in writes and _digest(path) != reads[key]:
                raise ValueError(f"Input changed during capture: {key}")
        outputs = {key: _digest(root / key) for key in sorted(writes)}
        receipt.update(schema="docforge.python-opens.v1", script=actor,
                       inputs=reads, outputs=outputs)
    finally:
        _active.release()
