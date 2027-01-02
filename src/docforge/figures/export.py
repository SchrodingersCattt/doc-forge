"""Inspect, export and publish one resolved figure without running analysis."""

from __future__ import annotations

import json
import os
import re
from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from lxml import etree
from PIL import Image

from ..contracts import Actor, Binding, Capability, CapabilityReport, InputPin, Receipt, ResourceRef, Snapshot, digest_bytes, utc_timestamp
from ..data import DataError, UsageSet, parse_pointer, parse_table_selector
from ..html import check_html_contract, render_resource_page
from ..html.metadata import absolute_path_problems, build_metadata, is_path_text
from ..publish import VerificationError, publish_files, staged_output
from .draw import SVG_NS, html_fragment, raster_tree, svg_tree
from .resolve import ResolvedFigure, _pixels


FORMATS = ("html", "png", "svg", "pdf")
_MEDIA = {"html": "text/html", "png": "image/png", "svg": "image/svg+xml", "pdf": "application/pdf"}


@dataclass(frozen=True)
class FigureInspection:
    fragment: str
    inspection: dict[str, Any]


def _public_upstream(refs: tuple[str, ...], panel_id: str) -> list[str]:
    """Check decoded data selector fields before exposing lineage from a receipt."""

    for text in refs:
        ref = ResourceRef.parse(text)
        selector = ref.selector
        fields = (selector,)
        try:
            if ref.kind == "data" and selector.startswith("/"):
                fields = parse_pointer(selector)
            elif ref.kind == "data" and selector.startswith(("row[", "column/")):
                selected = parse_table_selector(selector)
                fields = (selected.column, *(field for condition in selected.conditions for field in condition))
        except DataError:
            # Imported receipts can carry externally defined selectors.
            # Check their raw text even when a local selector grammar does not match.
            pass
        if any(is_path_text(field) for field in fields):
            raise ValueError(f"panel {panel_id}: upstream evidence selector contains a machine path")
    return list(refs)


def inspect_figure(figure: ResolvedFigure) -> FigureInspection:
    """Return a fragment and its authorized plot records for document or standalone HTML."""

    resources: dict[str, Any] = {
        str(figure.ref): {"state": "current", "version": figure.version, "width_mm": figure.spec.width_mm,
                          "height_mm": figure.spec.height_mm,
                          "panels": [str(figure.panel_ref(panel.spec.id)) for panel in figure.panels]},
    }
    for panel in figure.panels:
        panel_ref = str(figure.panel_ref(panel.spec.id))
        entry: dict[str, Any] = {"label": panel.spec.title or panel.spec.id, "state": "current",
                                 "version": figure.version, "kind": panel.spec.kind}
        resources[panel_ref] = entry
        if panel.source is not None:
            source_ref = panel.source.ref
            source_version = ResourceRef.parse(source_ref).version
            series_ref = str(figure.series_ref(panel.spec.id))
            entry["upstream"] = [series_ref]
            resources[series_ref] = {
                "label": "Plotted series", "state": "current", "version": figure.version,
                "rows": len(panel.points), "upstream": [str(point.ref) for point in panel.points],
            }
            resources[source_ref] = {"state": "current", "version": source_version, "evidence": panel.evidence,
                                     "operation": panel.operation, "upstream": _public_upstream(panel.upstream, panel.spec.id)}
            for point in panel.points:
                record = resources.setdefault(str(point.ref), {
                    "state": "current", "version": point.ref.version, "record": {},
                    "operation": panel.operation, "evidence": panel.evidence, "upstream": [source_ref], "units": {},
                })
                record["record"].update(point.fields)
                record["units"].update(panel.units)
        elif panel.provider_report is not None:
            entry["provider"] = panel.spec.provider
            entry["capabilities"] = panel.provider_report.to_dict()
            for mark in panel.marks:
                resources[str(figure.mark_ref(panel.spec.id, mark))] = {
                    "state": "current", "version": figure.version, "record": dict(mark.fields), "upstream": [panel_ref],
                }
    inspection = {"snapshot": figure.version, "resources": resources}
    build_metadata(inspection, resource=str(figure.ref))  # Apply the same privacy and handle rules to standalone fragments.
    return FigureInspection(html_fragment(figure), inspection)


def _vector_pdf(figure: ResolvedFigure) -> bytes | None:
    """Convert the composed SVG with the optional renderer, or return None when it is not installed."""

    try:
        import pymupdf as fitz
    except ImportError:
        return None
    svg = etree.tostring(svg_tree(figure, interactive=False), encoding="utf-8")
    with fitz.open(stream=svg, filetype="svg") as drawing, fitz.open(stream=drawing.convert_to_pdf(), filetype="pdf") as document:
        return document.tobytes(garbage=3, deflate=True, no_new_id=True)


def _capabilities(figure: ResolvedFigure, format: str, *, vector_pdf: bool = False) -> CapabilityReport:
    interactive = format == "html"
    selectable = [bool(panel.points or panel.marks) for panel in figure.panels]
    native = any(selectable)
    raster = any(panel.raster for panel in figure.panels)
    selection = "supported" if interactive and all(selectable) else "degraded" if interactive and native else "unsupported"
    raster_only = any(panel.raster and not (panel.vector and format != "html") for panel in figure.panels)
    drawn = format in {"svg", "html"} or vector_pdf
    vector = "degraded" if drawn and raster_only else "supported" if drawn else "unavailable" if format == "pdf" else "unsupported"
    return CapabilityReport(f"figure-{format}", (
        Capability("figure.composition", "supported", "saved grid, insets, shared domains and legend with stable panel ids"),
        Capability("figure.mark-selection", selection, "native marks and the data table link to their locked rows"
                   if interactive and native else "this rendition has no interactive mark selection"),
        Capability("figure.zoom", "unsupported", "no plot or scene zoom control in this rendition"),
        Capability("figure.vector", vector, "vector axes and marks with raster assets" if vector == "degraded"
                   else "vector axes and marks" if vector == "supported" else "all panels are rasterized; vector PDF needs the optional PyMuPDF renderer"
                   if vector == "unavailable" else "all panels are rasterized"),
        Capability("figure.physical-size", "degraded" if interactive else "supported",
                   "responsive offline layout uses the saved aspect ratio" if interactive else "saved dimensions are encoded"),
    ))


@dataclass(frozen=True)
class FigureArtifact:
    ref: ResourceRef
    format: str
    payload: bytes
    digest: str
    size_mm: tuple[float, float]
    size_px: tuple[int, int]
    receipt: Receipt
    capabilities: CapabilityReport
    usage: UsageSet

    @property
    def media_type(self) -> str:
        return _MEDIA[self.format]


def render_figure(figure: ResolvedFigure, *, format: str = "png", actor: Actor | None = None) -> FigureArtifact:
    """Produce real publication or inspection bytes and bind them in a render receipt."""

    if format not in FORMATS:
        raise ValueError(f"figure format must be one of {', '.join(FORMATS)}")
    actor = actor or Actor("tool", "docforge.figures")
    if absolute_path_problems(actor.to_dict()):
        raise ValueError("figure render actor contains a machine path")
    vector_pdf = _vector_pdf(figure) if format == "pdf" else None
    if format == "html":
        view = inspect_figure(figure)
        rendered = render_resource_page(view.fragment, ref=figure.ref, inspection=view.inspection, title=figure.spec.id)
        if not rendered.ok:
            raise VerificationError("figure HTML rendering failed", diagnostics=rendered.errors)
        payload = rendered.html.encode("utf-8")
    elif format == "svg":
        payload = etree.tostring(svg_tree(figure, interactive=False), encoding="utf-8", xml_declaration=True)
    elif vector_pdf is not None:
        payload = vector_pdf
    else:
        stream = BytesIO()
        image = raster_tree(figure)
        if format == "png":
            image.save(stream, format="PNG", dpi=(figure.spec.dpi, figure.spec.dpi))
        else:
            image.save(stream, format="PDF", resolution=figure.spec.dpi, creationDate=None, modDate=None)
        payload = stream.getvalue()

    digest = digest_bytes(payload)
    size = (figure.spec.width_mm, figure.spec.height_mm)
    pixels = _pixels(figure.spec)
    capabilities = _capabilities(figure, format, vector_pdf=vector_pdf is not None)
    spec_pin = figure.pins[0]
    receipt = Receipt(
        kind="figure.render", subject=str(figure.ref), actor=actor,
        evidence="recorded", status="pass",
        inputs=(Binding("figure-spec", str(ResourceRef("figure", figure.spec.id, version=spec_pin.digest, selector="spec")),
                        spec_pin.digest), *figure.bindings),
        outputs=(Binding("figure-export", str(figure.ref), digest),),
        parameters={
            "format": format, "width_mm": size[0], "height_mm": size[1], "dpi": figure.spec.dpi,
            "width_px": pixels[0], "height_px": pixels[1],
            "pins": [pin.to_dict() for pin in figure.pins],
            "capabilities": capabilities.to_dict(),
            **({"pdf_content": "raster" if vector_pdf is None else "vector"} if format == "pdf" else {}),
            "providers": {panel.spec.id: panel.provider_report.to_dict() for panel in figure.panels
                          if panel.provider_report is not None},
        },
        limitations=tuple(item.detail for item in capabilities.capabilities if item.status != "supported" and item.detail),
        created_at=utc_timestamp(),
    )
    return FigureArtifact(figure.ref, format, payload, digest, size, pixels, receipt, capabilities, figure.usage)


@dataclass(frozen=True)
class FigureWriteResult:
    output: Path
    receipt: Path
    usage: Path
    digest: str


def _verify(artifact: FigureArtifact, payload: bytes) -> None:
    receipt = artifact.receipt
    if (receipt.kind, receipt.evidence, receipt.status) != ("figure.render", "recorded", "pass"):
        raise VerificationError("figure export requires a passing recorded render receipt")
    expected = Binding("figure-export", str(artifact.ref), artifact.digest)
    if digest_bytes(payload) != artifact.digest or artifact.receipt.subject != str(artifact.ref) or artifact.receipt.outputs != (expected,):
        raise VerificationError("figure bytes and output receipt do not agree")
    params = artifact.receipt.parameters
    size = (params.get("width_mm"), params.get("height_mm"))
    pixels = (params.get("width_px"), params.get("height_px"))
    if (size, pixels, params.get("format")) != (artifact.size_mm, artifact.size_px, artifact.format):
        raise VerificationError("figure dimensions or format disagree with the render receipt")
    snapshot = Snapshot(tuple(InputPin.from_dict(pin) for pin in params["pins"]))
    if snapshot.digest != artifact.ref.version:
        raise VerificationError("figure version disagrees with the render receipt's input pins")
    if artifact.format == "html":
        report = check_html_contract(payload)
        if not report.ok:
            raise VerificationError("HTML figure failed the inspection contract", report=report, diagnostics=report.diagnostics)
    elif artifact.format == "png":
        with Image.open(BytesIO(payload), formats=["PNG"]) as picture:
            if picture.size != artifact.size_px:
                raise VerificationError("PNG figure has the wrong pixel dimensions")
            dpi = picture.info.get("dpi", ())
            if len(dpi) != 2 or any(abs(value - artifact.receipt.parameters["dpi"]) > 0.05 for value in dpi):
                raise VerificationError("PNG figure has incorrect physical resolution")
            picture.verify()
    elif artifact.format == "svg":
        root = etree.fromstring(payload, parser=etree.XMLParser(resolve_entities=False, no_network=True))
        if root.tag != f"{{{SVG_NS}}}svg" or root.getroottree().docinfo.doctype:
            raise VerificationError("SVG figure has an invalid root")
        for dimension, value in zip(("width", "height"), artifact.size_mm):
            if root.get(dimension) != f"{value:.8g}mm":
                raise VerificationError("SVG figure has incorrect physical dimensions")
    else:
        if not (payload.startswith(b"%PDF-") and payload.rstrip().endswith(b"%%EOF")):
            raise VerificationError("PDF figure has an invalid file envelope")
        page = re.search(rb"/MediaBox\s*\[\s*0(?:\.0+)?\s+0(?:\.0+)?\s+([0-9.]+)\s+([0-9.]+)\s*\]", payload)
        expected = (tuple(value * 72 / 25.4 for value in artifact.size_mm) if params.get("pdf_content") == "vector"
                    else tuple(pixels * 72 / params["dpi"] for pixels in artifact.size_px))
        if page is None or any(abs(float(actual) - target) > 0.01 for actual, target in zip(page.groups(), expected)):
            raise VerificationError("PDF figure has incorrect physical dimensions")


def write_figure(artifact: FigureArtifact, output: str | os.PathLike[str], *, force: bool = False) -> FigureWriteResult:
    """Publish a verified export, its render receipt and its docforge.usage.v1 sidecar together."""

    path = Path(output)
    suffixes = {".html", ".htm"} if artifact.format == "html" else {f".{artifact.format}"}
    if path.suffix.lower() not in suffixes:
        raise ValueError(f"figure {artifact.format} output needs extension {', '.join(sorted(suffixes))}")
    receipt_path = path.with_name(path.name + ".receipt.json")
    usage_path = path.with_name(path.name + ".usage.json")
    sidecars = ((receipt_path, artifact.receipt.to_dict()), (usage_path, artifact.usage.to_dict()))
    with ExitStack() as stack:
        staged = stack.enter_context(staged_output(path))
        staged.write_bytes(artifact.payload)
        _verify(artifact, staged.read_bytes())
        pairs = [(staged, path)]
        for destination, record in sidecars:
            temporary = stack.enter_context(staged_output(destination))
            temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            if json.loads(temporary.read_bytes()) != record:
                raise VerificationError(f"figure sidecar verification failed for {destination.name}")
            pairs.append((temporary, destination))
        publish_files(pairs, overwrite=force)
    return FigureWriteResult(path, receipt_path, usage_path, artifact.digest)
