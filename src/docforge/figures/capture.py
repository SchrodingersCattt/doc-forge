"""Saved scene captures, so a figure can be exported where its scene renderer is not installed."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..contracts import Actor, Binding, CapabilityReport, Receipt, ResourceRef, canonical_json, digest_bytes, digest_json, read_receipt, write_receipt
from ..html.metadata import absolute_path_problems
from ..pipeline.models import confined_path
from ..publish import publish_files, staged_output
from .model import FigureSpec, PanelSpec, json_value

if TYPE_CHECKING:
    from .resolve import ResolvedFigure


CAPTURE_DIRECTORY = "figures/captures"
_KIND = "figure.scene-capture"


@dataclass(frozen=True)
class SavedCapture:
    payload: bytes
    provider_version: str
    capabilities: CapabilityReport
    marks: tuple[Mapping[str, Any], ...] = ()
    interactive: Mapping[str, Any] | None = None


def capture_files(figure_id: str, panel: PanelSpec) -> tuple[str, str]:
    """The workspace-relative image and receipt of one saved scene panel."""

    image = f"{CAPTURE_DIRECTORY}/{figure_id}/{panel.id}.png"
    return image, image + ".receipt.json"


def _state(spec: FigureSpec, panel: PanelSpec, size_px: tuple[int, int]) -> str:
    return digest_json({"figure": spec.id, "panel": panel.id, "provider": panel.provider,
                        "settings": json_value(panel.settings), "size_px": list(size_px)})


def _inputs(spec: FigureSpec, panel: PanelSpec, digests: Mapping[str, str]) -> tuple[Binding, ...]:
    return tuple(
        Binding("scene-input", str(ResourceRef("figure", spec.id, part=f"{panel.id}/{name}", version=digest)), digest)
        for name, digest in sorted(digests.items())
    )


def _without_selectors(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _without_selectors(item) for key, item in value.items() if key != "selector"}
    return [_without_selectors(item) for item in value] if isinstance(value, (list, tuple)) else value


def _interactive_text(panel_id: str, interactive: Mapping[str, Any]) -> str:
    """Store the view as JSON text: a JSON Pointer selector looks like an absolute path to the receipt check."""

    if absolute_path_problems(_without_selectors(interactive)):
        raise ValueError(f"panel {panel_id}: the interactive view contains a machine path")
    return canonical_json(json_value(interactive))


def save_captures(figure: ResolvedFigure, workspace: str | os.PathLike[str], *, overwrite: bool = False) -> tuple[Path, ...]:
    """Save each scene panel's rendered state with a receipt that binds its inputs, settings and provider."""

    from .resolve import provider_size

    root = Path(workspace).resolve(strict=True)
    versions = {pin.id: pin.digest for pin in figure.pins if pin.role == "scene-provider"}
    written = []
    for panel in figure.panels:
        if panel.spec.kind != "scene":
            continue
        assert panel.provider_report is not None
        image, receipt_path = (confined_path(root, name) for name in capture_files(figure.spec.id, panel.spec))
        prefix = str(ResourceRef("figure", figure.spec.id, part=panel.spec.id)) + "/"
        digests = {ref.part.partition("/")[2]: binding.digest for binding in figure.bindings
                   if binding.role == "scene-input" and (ref := ResourceRef.parse(binding.ref)).part
                   and str(ref).startswith(prefix)}
        digest = digest_bytes(panel.raster)
        target = str(ResourceRef("figure", figure.spec.id, part=f"{panel.spec.id}/capture", version=digest))
        receipt = Receipt(
            kind=_KIND, subject=target, actor=Actor("tool", panel.spec.provider), evidence="recorded", status="pass",
            inputs=_inputs(figure.spec, panel.spec, digests), outputs=(Binding("scene-capture", target, digest),),
            parameters={
                "state": _state(figure.spec, panel.spec, provider_size(figure.spec, panel.spec.id)),
                "provider_version": versions[panel.spec.id], "capabilities": panel.provider_report.to_dict(),
                **({"marks": [{"key": dict(mark.key), "fields": dict(mark.fields), "box": list(mark.box)} for mark in panel.marks]}
                   if panel.marks else {}),
                **({"interactive": _interactive_text(panel.spec.id, panel.interactive)} if panel.interactive is not None else {}),
            },
        )
        image.parent.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            staged = stack.enter_context(staged_output(image))
            staged.write_bytes(panel.raster)
            temporary = stack.enter_context(staged_output(receipt_path))
            write_receipt(receipt, temporary.parent, temporary.name, overwrite=True)
            publish_files([(staged, image), (temporary, receipt_path)], overwrite=overwrite)
        written.append(image)
    return tuple(written)


def load_capture(
    root: Path, spec: FigureSpec, panel: PanelSpec, digests: Mapping[str, str], size_px: tuple[int, int],
) -> SavedCapture | None:
    """Read a saved capture only when it still describes this exact scene state."""

    image, receipt_path = capture_files(spec.id, panel)
    try:
        receipt = read_receipt(root, receipt_path)
        payload = confined_path(root, image, allow_missing=False).read_bytes()
    except FileNotFoundError:
        return None
    parameters: Mapping[str, Any] = receipt.parameters
    digest = digest_bytes(payload)
    if receipt.kind != _KIND or receipt.status != "pass" or [item.digest for item in receipt.outputs] != [digest]:
        raise ValueError(f"panel {panel.id}: the saved scene capture does not match its receipt")
    if receipt.inputs != _inputs(spec, panel, digests) or parameters.get("state") != _state(spec, panel, size_px):
        raise ValueError(f"panel {panel.id}: the saved scene capture is stale; render the scene and save it again")
    return SavedCapture(payload, str(parameters["provider_version"]), CapabilityReport.from_dict(parameters["capabilities"]),
                        tuple(json_value(parameters.get("marks", ()))), json.loads(parameters["interactive"]) if "interactive" in parameters else None)
