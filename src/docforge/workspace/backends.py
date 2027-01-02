"""HTML projection and measured PDF from the corresponding staged DOCX."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from ..adapters.inlines import citation_command
from ..compile.backends import Backend, BackendResult, BuildContext, get_backend, register_backend
from ..contracts import Capability, CapabilityReport
from ..latex_syntax import CITATION_COMMANDS, split_citation_keys
from ..pipeline.models import ArtifactRef
from ..semantic import BlockNode, InlineNode, SemanticDocument
from .presentation import PptxConfig, build_pptx, check_config


@dataclass(frozen=True)
class HtmlConfig:
    """Options for scientific HTML that do not go through a Word template.

    ``bibliography`` and ``metadata`` are workspace-relative. When
    ``bibliography`` is set, an HTML-only build numbers citations itself.
    The default ``shared`` policy inherits matching keys and numbers new entries from S1.
    ``citation_inheritance`` ``command`` keeps companion ``\\mainref`` numbers
    and an ``S`` sequence for ordinary citations. ``continue`` reuses the
    companion number for ordinary citations and continues that sequence for
    keys the companion did not use.
    """

    title: str = ""
    metadata: Path | None = None
    bibliography: Path | None = None
    citation_format: Literal["bracket", "bracketed", "superscript", "superscript-bracketed"] = "bracket"
    citation_numbering: Literal["first-citation", "source-order"] = "first-citation"
    bibliography_scope: Literal["auto", "all", "new-only"] = "auto"
    bibliography_profile: Literal["plain", "markdown"] = "plain"
    citation_inheritance: Literal["shared", "command", "continue"] = "shared"


@dataclass(frozen=True)
class PdfConfig:
    engine: Literal["auto", "word", "libreoffice"] = "auto"


def _projection(context: BuildContext):
    if context.projection is None:
        raise ValueError(f"{context.backend} requires policy.scientific")
    return context.projection


def _apply_citation_map(document: SemanticDocument, context: BuildContext, fallback_style: str) -> SemanticDocument:
    citation_map = context.stage.inputs.get(f"{context.target}.citations")
    if citation_map is None:
        return document
    from ..markdown.citations import CitationStyle, format_citation_labels

    content = json.loads(context.stage.artifact_path(citation_map).read_text(encoding="utf-8"))
    numbers = content["citation_map"]
    inherited = content.get("inherited_citation_map", {})
    style_name = content.get("citation_format", fallback_style)
    # Older portable records only have the flat map and the caller's setting.
    style = CitationStyle.by_name("bracketed" if style_name in {"template", "bracket"} else style_name)

    def citation_labels(node: InlineNode) -> list[str | int]:
        domain = inherited if CITATION_COMMANDS[citation_command(node)].inherited else {}
        keys = split_citation_keys(node.attr("keys"))
        if missing := [key for key in keys if key not in domain and key not in numbers]:
            raise ValueError(f"DOCX citation map lacks {', '.join(missing)}")
        return [domain[key] if key in domain else numbers[key] for key in keys]

    def inlines(nodes: tuple[InlineNode, ...]) -> tuple[InlineNode, ...]:
        rendered: list[InlineNode] = []
        index = 0
        while index < len(nodes):
            node = nodes[index]
            index += 1
            if node.kind != "citation":
                rendered.append(replace(node, children=inlines(node.children)) if node.children else node)
                continue

            # Whitespace between citations belongs to the cluster. Any
            # whitespace after the last citation remains in the document.
            labels = citation_labels(node)
            for next_index in range(index, len(nodes)):
                following = nodes[next_index]
                if following.kind == "citation":
                    labels.extend(citation_labels(following))
                    index = next_index + 1
                elif following.kind != "text" or following.text.strip():
                    break
            if style.superscript:
                while rendered and rendered[-1].kind == "text":
                    preceding = rendered.pop()
                    if trimmed := preceding.text.rstrip():
                        rendered.append(replace(preceding, text=trimmed))
                        break
            kind = "superscript" if style.superscript else "text"
            rendered.append(replace(node, kind=kind, text=style.visible(format_citation_labels(labels))))
        return tuple(rendered)

    def block(node: BlockNode) -> BlockNode:
        return replace(node, inlines=inlines(node.inlines),
                       children=tuple(block(item) for item in node.children))

    return replace(document, blocks=tuple(block(item) for item in document.blocks))


def _html_writes_citations(config: HtmlConfig) -> bool:
    return config.bibliography is not None


def build_html(context: BuildContext) -> BackendResult:
    from ..html import render_document, write_html

    projection = _projection(context)
    metadata = {**projection.inspection, "snapshot": context.snapshot.digest}
    if projection.canonical_revision:
        metadata["canonical_source_revision"] = projection.canonical_revision
    document = _apply_citation_map(projection.document, context, projection.citation_format)
    config = context.config
    statements = [Capability("document.structure", "supported"), Capability("inspection.handles", "supported")]
    docx_map = context.stage.inputs.get(f"{context.target}.citations")
    if docx_map is not None:
        from .citations import complete_from_docx

        record = json.loads(context.stage.artifact_path(docx_map).read_text(encoding="utf-8"))
        document = complete_from_docx(
            document, record, projection.reference_texts, root=context.workspace, target=context.target,
            title=config.title, metadata=None if config.metadata is None else str(config.metadata),
        )
        if projection.reference_texts is None and record.get("reference_keys"):
            statements.append(Capability(
                "document.bibliography", "degraded", "the DOCX lists references that this HTML omits",
            ))
    html = render_document(
        document,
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
    artifacts = [context.output_artifact("text/html"), sidecar]
    if context.citations_output is not None:
        record = projection.citation_record
        if not isinstance(record, dict):
            raise ValueError(f"target {context.target}: the HTML citation map was not prepared")
        context.citations_output.write_text(
            json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )
        artifacts.append(context.citations_artifact())
    return BackendResult(
        tuple(artifacts),
        CapabilityReport(context.backend, tuple(statements)),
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
    from ..docxmd.verify import render_pdf
    from .pdf_engine import resolve_pdf_renderer

    _projection(context)
    docx = context.stage.inputs[f"{context.target}.docx"]
    source = context.stage.artifact_path(docx)
    renderer = resolve_pdf_renderer(context.config.engine)
    identity = renderer.to_dict()
    if identity != context.stage.parameters.get("pdf_renderer"):
        raise ValueError(f"target {context.target}: native PDF renderer changed after planning")
    if renderer.engine == "libreoffice":
        rendered = _libreoffice_pdf(str(renderer.executable), source, context.output)
    else:
        try:
            rendered = render_pdf(source, context.output.parent, "word")
        except Exception as exc:  # The native renderer can include local paths in its errors.
            raise ValueError(f"Word could not convert {source.name} to PDF ({type(exc).__name__})") from None
    if rendered != context.output:
        raise ValueError("the PDF renderer wrote a file other than the planned output")
    try:
        import pymupdf as fitz
    except ImportError as exc:
        raise ValueError("scientific PDF readback needs the docforge[pdf] extra") from exc
    with fitz.open(rendered) as document:
        if not document.is_pdf or document.page_count == 0:
            raise ValueError("the render engine produced a PDF with no readable pages")
        pages = document.page_count
    if resolve_pdf_renderer(context.config.engine).to_dict() != identity:
        raise ValueError(f"target {context.target}: native PDF renderer changed during rendering")
    return BackendResult(
        (context.output_artifact("application/pdf"),),
        CapabilityReport(context.backend, (Capability("render.pdf", "supported"),)),
        provenance={"engine": renderer.engine, "renderer": identity, "pages": pages, "source_docx_sha256": docx.sha256},
    )


WORKSPACE_BACKENDS = (
    Backend("scientific-html", ("markdown", "latex"), "html", HtmlConfig, build_html,
            citations=_html_writes_citations,
            limitations=("continuous screen layout with offline inspection",)),
    Backend("scientific-pdf", ("markdown", "latex"), "pdf", PdfConfig, build_pdf,
            limitations=("the selected native render engine determines pagination",)),
    Backend("scientific-pptx", ("markdown", "latex"), "pptx", PptxConfig, build_pptx, check=check_config,
            limitations=("slides are not rendered: whether text fits its box is not measured",
                         "no template, notes, animation or inspection handles")),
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
