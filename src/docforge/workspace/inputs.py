"""Record the scientific files read by workspace planning for later verification."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..contracts import InputPin, Receipt, digest_file, digest_json, parse_ref, read_receipt
from ..data import DataRegistry, load_registry
from ..data.observe import declared_local_files
from ..pipeline.models import Diagnostic, confined_path
from .policy import ScientificPolicy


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


def registry_paths(registry: DataRegistry) -> set[str]:
    return {path for artifact in registry.artifacts for path in (artifact.path, artifact.receipt) if path}


def _data_receipt(root: Path, path: str) -> Receipt | None:
    try:
        if confined_path(root, path, allow_missing=False).is_file():
            return read_receipt(root, path)
    except (OSError, ValueError, RecursionError):
        return None  # The data resolver diagnoses the unavailable or invalid receipt when used.
    return None


def _producer_files(receipt: Receipt) -> tuple[tuple[str, int, str], ...]:
    try:
        pins = declared_local_files(receipt)
    except ValueError:
        return ()
    return tuple(
        (category, index, path)
        for role, category in (("code", "code"), ("input", "unregistered_inputs"))
        for index, path in enumerate((pin.path for pin in pins if pin.role == role), start=1)
    )


def declared_scientific_paths(root: Path, settings: ScientificPolicy) -> set[str]:
    """Find protected files from declarations without resolving any unselected resource."""
    from ..figures import capture_files, load_figure

    figure_paths = {path for target in settings.targets.values() for path in target.figures.values()}
    files = set(figure_paths)
    for path in figure_paths:
        try:
            location = confined_path(root, path, allow_missing=False)
            if not location.is_file():
                continue
            figure = load_figure(location)
        except (OSError, ValueError, RecursionError):
            continue
        files.update(relative for panel in figure.panels for relative in panel.input_files().values())
        files.update(relative for panel in figure.panels if panel.kind == "scene"
                     for relative in capture_files(figure.id, panel))

    try:
        if not confined_path(root, settings.registry, allow_missing=False).is_file():
            return files
        registry = load_registry(root, settings.registry)
    except (OSError, ValueError, RuntimeError):
        return files  # The compile plan still holds the initial paths and verifies the registry pin.
    files.update(registry_paths(registry))
    # The registry already enumerates the transitive registered inputs, so a
    # single pass covers each receipt without reading payloads or resolving the lock.
    receipt_paths = {artifact.receipt for artifact in registry.artifacts if artifact.receipt}
    for path in receipt_paths:
        if (receipt := _data_receipt(root, path)) is not None:
            files.update(relative for _, _, relative in _producer_files(receipt))
    return files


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
        receipt = _data_receipt(self.root, artifact.receipt)
        if receipt is None:
            return
        for binding in receipt.inputs:
            ref = parse_ref(binding.ref)
            if ref.kind == "data":
                self.data(ref.id)
        for category, index, relative in _producer_files(receipt):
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
