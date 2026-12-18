"""Optional inspection of explicitly selected, digest-bound local structures."""

from __future__ import annotations

import hashlib
import os
import tempfile
import json
import threading
from pathlib import Path

from .sanitize import script_json


def structure_format(path: Path, name: str | None = None, *, include_ase=True):
    try:
        from mat_viewer.formats import structure_format as identify
        from mat_viewer.render.structure_preview import structure_preview  # noqa: F401
    except ImportError:
        return None
    return identify(path, name, include_ase=include_ase)


def digest_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(2**20), b""):
            digest.update(block)
    return digest.hexdigest()


class StructureAsset:
    """No request-supplied filenames, formats, frame numbers or code."""

    def __init__(self, path: Path, digest: str, options: dict):
        self.path = path.resolve(strict=True)
        self.digest = digest
        self.options = options
        self.lock = threading.Lock()
        token = hashlib.sha256(
            (digest + json.dumps(options, sort_keys=True)).encode()
        ).hexdigest()
        self.name = "structure-" + token
        self.cached = None

    def payload(self):
        """Return validated, data-only coordinates to the compiling application."""
        from mat_viewer.render.structure_preview import structure_preview

        if self.path.resolve() != self.path or digest_file(self.path) != self.digest:
            raise ValueError("Structure no longer matches the evidence digest")
        value = self._cached_preview(structure_preview)
        if digest_file(self.path) != self.digest:
            raise ValueError("Structure changed during preparation")
        return value

    def read_bytes(self):
        with self.lock:
            if self.cached is None:
                value = self.payload()
                encoded = script_json(script_json(value))
                self.cached = f'window.DocForgePanels["{self.name}"]=JSON.parse({encoded});'.encode()
            return self.cached

    def _cached_preview(self, render):
        """Optional trusted local cache, never interpreted as executable script."""
        cache = os.environ.get("DOCFORGE_STRUCTURE_CACHE")
        if not cache:
            return render(self.path, **self.options)
        from importlib.metadata import version
        import mat_viewer

        directory = Path(cache)
        directory.mkdir(parents=True, exist_ok=True)
        code = digest_file(Path(render.__code__.co_filename))
        signature = "|".join(
            (
                self.name,
                code,
                mat_viewer.__version__,
                version("molcrys-kit"),
                version("ase"),
            )
        )
        key = hashlib.sha256(signature.encode()).hexdigest()
        target = directory / (key + ".json")
        if target.is_file():
            try:
                data = target.read_bytes()
                checksum, raw = data.split(b"\n", 1)
                if hashlib.sha256(raw).hexdigest().encode() == checksum:
                    return json.loads(raw)
            except (OSError, ValueError):
                pass
        value = render(self.path, **self.options)
        if digest_file(self.path) != self.digest:
            raise ValueError("Structure changed during preparation")
        raw = script_json(value).encode()
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
            f.write(hashlib.sha256(raw).hexdigest().encode() + b"\n" + raw)
        Path(f.name).replace(target)
        return value
