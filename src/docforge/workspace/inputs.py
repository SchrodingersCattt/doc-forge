"""Record the scientific files read by workspace planning for later verification."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..contracts import InputPin, digest_file, digest_json, parse_ref, read_receipt
from ..data import DataRegistry
from ..pipeline.models import Diagnostic, confined_path


@dataclass(frozen=True)
class FilePin:
    id: str
    path: str
    digest: str | None
    directory: bool = False

    def snapshot_pin(self) -> InputPin:
        return InputPin("scientific", self.id, self.digest or digest_json({"state": "missing"}))


def _digest(root: Path, path: str, directory: bool) -> str | None:
    try:
        location = confined_path(root, path, allow_missing=False)
    except FileNotFoundError:
        return None
    if not directory:
        if not location.is_file():
            raise ValueError("scientific input must be a regular file")
        return digest_file(location)
    if not location.is_dir():
        raise ValueError("scientific receipt store must be a directory")
    return digest_json({
        item.name: digest_file(confined_path(root, f"{path}/{item.name}", allow_missing=False))
        for item in sorted(location.iterdir()) if item.suffix == ".json" and item.name.startswith("o.")
    })


class WorkspaceInputs:
    def __init__(self, root: Path, registry: DataRegistry) -> None:
        self.root = root
        self.registry = registry
        self.files: dict[tuple[str, bool], FilePin] = {}
        self.used_data: set[str] = set()
        self.protected_paths: set[str] = set()

    def add(self, id: str, relative: str, *, directory: bool = False) -> FilePin:
        key = relative, directory
        if key not in self.files:
            self.files[key] = FilePin(id, relative, _digest(self.root, relative, directory), directory)
        return self.files[key]

    def data(self, id: str) -> None:
        if id in self.used_data:
            return
        self.used_data.add(id)
        artifact = self.registry.find(id)
        if artifact is None:
            return
        self.add(f"data.{id}", artifact.path)
        if not artifact.receipt:
            return
        self.add(f"data-receipt.{id}", artifact.receipt)
        try:
            receipt = read_receipt(self.root, artifact.receipt)
        except (OSError, ValueError):
            return  # The data resolver diagnoses the unavailable or invalid receipt.
        for binding in receipt.inputs:
            ref = parse_ref(binding.ref)
            if ref.kind == "data":
                self.data(ref.id)
        if receipt.actor.id == "docforge.data.recorded_run" and receipt.evidence == "recorded":
            for category in ("code", "unregistered_inputs"):
                paths = receipt.parameters.get(category, {})
                if not isinstance(paths, dict):
                    continue
                for index, relative in enumerate(sorted(paths), start=1):
                    self.add(f"{category}.{id}.{index}", relative)

    def verify(self) -> tuple[Diagnostic, ...]:
        return verify_files(self.root, tuple(self.files.values()))


def verify_files(root: Path, files: tuple[FilePin, ...]) -> tuple[Diagnostic, ...]:
    findings = []
    for pin in files:
        try:
            current = _digest(root, pin.path, pin.directory)
        except (OSError, ValueError):
            current = "unreadable"
        if current != pin.digest:
            findings.append(Diagnostic(
                "error", "workspace.input_changed", f"scientific input {pin.id} changed after it was pinned",
                details={"input": pin.id},
            ))
    return tuple(findings)
