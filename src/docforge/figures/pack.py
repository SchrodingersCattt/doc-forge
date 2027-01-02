"""Hand one figure to a place that holds neither the raw data nor the analysis code."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from ..contracts import Actor, Binding, Receipt, ResourceRef, digest_bytes, parse_ref, write_receipt
from ..data import DataRegistry, candidate_lock, read_registry, write_lock, write_registry
from ..pipeline.models import confined_path
from .capture import save_captures
from .model import FigureSpec
from .resolve import resolve_figure

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .resolve import FigureProvider, ResolvedFigure


def pack_figure(
    spec: FigureSpec, *, workspace: str | os.PathLike[str], output: str | os.PathLike[str],
    lock: str = "docforge.data.lock.json", registry: str = "docforge.data.json",
    providers: Mapping[str, FigureProvider] | None = None,
) -> Path:
    """Write a new directory from which the figure renders on its own.

    The accepted plot tables become imports whose receipts name the exact
    source version. Scene panels are stored with their captures. Raw inputs
    and producing code are not copied. The new directory is verified by
    resolving the figure inside it before it appears at *output*.
    """

    root = Path(workspace).resolve(strict=True)
    destination = Path(output).absolute()
    if destination.exists():
        raise FileExistsError(f"Output exists: {destination.name}")
    figure = resolve_figure(spec, workspace=root, lock=lock, registry=registry, providers=providers)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}-{uuid4().hex}.partial"
    staging.mkdir()
    try:
        def copy(relative: str) -> bytes:
            payload = confined_path(root, relative, allow_missing=False).read_bytes()
            target = confined_path(staging, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            return payload

        for panel in spec.panels:
            for relative in panel.input_files().values():
                copy(relative)
        sources = {ref.id: (ref, panel.source.digest) for panel in figure.panels if panel.source is not None
                   for ref in (parse_ref(panel.source.ref),)}
        artifacts = []
        if sources:
            declared = read_registry(root, registry)
            for name, (ref, digest) in sorted(sources.items()):
                artifact = declared.get(name)
                if digest_bytes(copy(artifact.path)) != digest:
                    raise ValueError(f"{ref}: the plot table changed while the figure was packed")
                receipt_path = f"receipts/{name}.import.json"
                # A distinct id keeps the absent source from reading as an older version of its own copy.
                source = Binding("source-version", str(ResourceRef("data", f"source.{name}", version=ref.version)), ref.version)
                write_receipt(Receipt(
                    "data.import", str(ResourceRef("data", name)), Actor("tool", "docforge.figures.pack"), "imported",
                    "not_applicable", inputs=(source,),
                    outputs=(Binding("output", str(ResourceRef("data", name)), digest),),
                    limitations=("raw inputs and producing code stay with the source workspace",),
                ), staging, receipt_path)
                artifacts.append(replace(artifact, receipt=receipt_path))
        packed = DataRegistry(tuple(artifacts))
        write_registry(staging, packed)
        write_lock(staging, candidate_lock(staging, packed))
        panels = tuple(
            replace(panel, dataset=str(ResourceRef("data", parse_ref(panel.dataset).id))) if panel.dataset else panel
            for panel in spec.panels
        )
        portable = replace(spec, panels=panels)
        declaration = confined_path(staging, f"figures/{spec.id}.json")
        declaration.parent.mkdir(parents=True, exist_ok=True)
        declaration.write_text(json.dumps(portable.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        save_captures(figure, staging)
        check = resolve_figure(portable, workspace=staging)

        def records(resolved: ResolvedFigure) -> list[list[tuple[object, ...]]]:
            return [[(point.ref.selector, point.x, point.y, point.series) for point in panel.points] for panel in resolved.panels]

        if records(check) != records(figure):
            raise ValueError(f"figure {spec.id}: the packed records differ from the source records")
        os.replace(staging, destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return destination


__all__ = ["pack_figure"]
