"""HTML projection and measured PDF from the corresponding staged DOCX."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from ..compile.backends import Backend, BackendResult, BuildContext, get_backend, register_backend
from ..contracts import Capability, CapabilityReport
from ..pipeline.models import ArtifactRef
from ..semantic import BlockNode, InlineNode, SemanticDocument


@dataclass(frozen=True)
class HtmlConfig:
    title: str = ""


@dataclass(frozen=True)
class PdfConfig:
    engine: Literal["auto", "word", "libreoffice"] = "auto"


def _projection(context: BuildContext):
    if context.projection is None:
        raise ValueError(f"{context.backend} requires policy.scientific")
    return context.projection


def _apply_citation_map(document: SemanticDocument, context: BuildContext, style: str) -> SemanticDocument:
    citation_map = context.stage.inputs.get(f"{context.target}.citations")
    if citation_map is None:
        return document
    content = json.loads(context.stage.artifact_path(citation_map).read_text(encoding="utf-8"))
    numbers = content["citation_map"]

    def inline(node: InlineNode) -> InlineNode:
        if node.kind == "citation":
            keys = [key.strip() for key in node.attr("keys").split(",") if key.strip()]
            if missing := [key for key in keys if key not in numbers]:
                raise ValueError(f"DOCX citation map lacks {', '.join(missing)}")
            labels = ", ".join(str(numbers[key]) for key in keys)
            if style == "superscript":
                return replace(node, kind="superscript", text=labels)
            return replace(node, kind="text", text=f"[{labels}]")
        if node.children:
            return replace(node, children=tuple(inline(child) for child in node.children))
        return node

    def block(node: BlockNode) -> BlockNode:
        return replace(node, inlines=tuple(inline(item) for item in node.inlines),
                       children=tuple(block(item) for item in node.children))

    return replace(document, blocks=tuple(block(item) for item in document.blocks))


def build_html(context: BuildContext) -> BackendResult:
    from ..html import render_document, write_html

    projection = _projection(context)
    metadata = {**projection.inspection, "snapshot": context.snapshot.digest}
    html = render_document(
        _apply_citation_map(projection.document, context, projection.citation_format),
        document_id=context.target, inspection=metadata,
        fragments=projection.fragments, asset_root=context.workspace,
        source_revision=projection.revision, title=context.config.title or None,
    )
    if html.errors:
        return BackendResult((), html.capabilities, diagnostics=html.errors)
    written = write_html(html, context.output)
    sidecar = ArtifactRef(
        f"{context.target}.html-checksum", context.auxiliary_role, written.checksum.name, "text/plain",
    )
    return BackendResult(
        (context.output_artifact("text/html"), sidecar),
        CapabilityReport(context.backend, (Capability("document.structure", "supported"),
                                           Capability("inspection.handles", "supported"))),
        html.diagnostics,
        {"html_fidelity": html.capabilities.to_dict(), "checksum": written.digest},
    )


def _libreoffice_pdf(executable: str, source: Path, output: Path) -> Path:
    # A per-render profile keeps the stage independent of any running office
    # session or another compile, including the preceding target in this plan.
    with TemporaryDirectory(prefix="docforge-office-", ignore_cleanup_errors=True) as temporary:
        profile = Path(temporary).resolve().as_uri()
        try:
            process = subprocess.run(
                [executable, f"-env:UserInstallation={profile}", "--headless", "--convert-to", "pdf",
                 "--outdir", str(output.parent), str(source)],
                capture_output=True, timeout=120, check=False,
            )
        except subprocess.TimeoutExpired:
            raise ValueError(f"LibreOffice timed out converting {source.name}") from None
        except OSError:
            raise ValueError("could not start the configured LibreOffice engine") from None
        if process.returncode or not output.is_file():
            raise ValueError(f"LibreOffice could not convert {source.name} to PDF")
    return output


def build_pdf(context: BuildContext) -> BackendResult:
    from ..docxmd.verify import _soffice, _word_available, render_pdf

    _projection(context)
    docx = context.stage.inputs[f"{context.target}.docx"]
    source = context.stage.artifact_path(docx)
    engine = context.config.engine
    office = _soffice()
    if engine == "auto":
        engine = "libreoffice" if office is not None else "word"
    if engine == "libreoffice" and office is not None:
        rendered = _libreoffice_pdf(office, source, context.output)
    elif engine == "word" and _word_available():
        try:
            rendered = render_pdf(source, context.output.parent, engine)
        except Exception as exc:  # The native renderer can include local paths in its errors.
            raise ValueError(f"Word could not convert {source.name} to PDF ({type(exc).__name__})") from None
    else:
        raise ValueError(f"scientific PDF needs the {engine} render engine; install it or select an available engine")
    if rendered != context.output:
        raise ValueError("the PDF renderer wrote a file other than the planned output")
    try:
        import fitz
    except ImportError as exc:
        raise ValueError("scientific PDF readback needs the docforge[pdf] extra") from exc
    with fitz.open(rendered) as document:
        if not document.is_pdf or document.page_count == 0:
            raise ValueError("the render engine produced a PDF with no readable pages")
        pages = document.page_count
    return BackendResult(
        (context.output_artifact("application/pdf"),),
        CapabilityReport(context.backend, (Capability("render.pdf", "supported"),)),
        provenance={"engine": engine, "pages": pages, "source_docx_sha256": docx.sha256},
    )


WORKSPACE_BACKENDS = (
    Backend("scientific-html", ("markdown", "latex"), "html", HtmlConfig, build_html,
            limitations=("continuous screen layout with offline inspection",)),
    Backend("scientific-pdf", ("markdown", "latex"), "pdf", PdfConfig, build_pdf,
            limitations=("the selected native render engine determines pagination",)),
)


def register_workspace_backends() -> None:
    for backend in WORKSPACE_BACKENDS:
        try:
            registered = get_backend(backend.name)
        except KeyError:
            register_backend(backend)
        else:
            if registered is not backend:
                raise ValueError(f"backend name {backend.name!r} is reserved for scientific compilation")
