"""The ``markdown-docx`` and ``tex-docx`` backends.

Both call the renderers behind ``docforge md2docx`` and ``docforge tex2docx``
through ``docforge.adapters.legacy``, with a namespace made from the typed
config.  The renderers are not changed, so the DOCX is what the command
produces from the same options.
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from ..contracts import Capability, CapabilityReport
from .backends import Backend, BackendResult, BuildContext
from .config import MarkdownDocxConfig, TexDocxConfig


DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
CITATIONS_SCHEMA = "docforge.compile.citations.v1"

_SIDECAR_OPTIONS = ("manifest_dir", "sidecar_dir", "checksum_path")
_NO_LOSS_REPORT = "the renderer does not measure fidelity losses, so none are reported"


def _check_markdown_docx(config: MarkdownDocxConfig) -> None:
    for name in _SIDECAR_OPTIONS:
        if getattr(config, name) is not None:
            raise ValueError(
                f"{name} cannot be used in a compile build: manifest.json and checksums.sha256 of the "
                "publication record every output, and an assembly sidecar would record staging paths"
            )


def _writes_citations(config: MarkdownDocxConfig) -> bool:
    return config.template is not None


def _citations_record(target: str, assembly: dict[str, Any], citation_base: Path | None) -> dict[str, Any]:
    """The portable part of an assembly manifest that a dependent target needs.

    The assembly manifest itself holds absolute paths of the machine and of
    the staging directory, so it is never published.
    """

    numbers = assembly["citation_map"]
    inherited = {}
    if citation_base is not None:
        from ..markdown.template import _load_citation_base

        inherited = {key: value for key, value in _load_citation_base(citation_base).items() if key in numbers}
    return {
        "schema": CITATIONS_SCHEMA,
        "target": target,
        "citation_map": numbers,
        "inherited_citation_map": inherited,
        "citation_format": assembly["verification"]["citation_format"],
        "used_citations": assembly["used_citations"],
        "reference_keys": assembly["reference_keys"],
        "citation_numbering": assembly["citation_numbering"],
        "bibliography_scope": assembly["bibliography_scope"],
        "numbering_prefix": assembly["numbering_prefix"],
    }


def build_markdown_docx(context: BuildContext) -> BackendResult:
    """Render the Markdown inputs with ``run_md2docx``.

    A template-backed build writes the assembly sidecars to a scratch
    directory outside the publication, keeps the citation numbering as
    ``<target>.citations.json`` and, when the target reuses the numbers of a
    dependency, passes that target's citation file as the citation base.
    """

    from ..adapters.legacy import run_md2docx

    config: MarkdownDocxConfig = context.config
    inputs = context.source.inputs
    if context.projection is not None and len(inputs) > 1:
        # The scientific projection has already joined the ordered sources and
        # rewritten image paths. Rendering every author file again would
        # duplicate that projection.
        inputs = (context.projection.source,)
    namespace = config.to_namespace(inputs, context.output, root=context.workspace)
    if context.projection is not None:
        namespace._figure_sizes = context.projection.figure_sizes(context.workspace)
        namespace._clean_core_comments = True
    statements = [Capability("render.docx", "supported")]
    if config.skip_images:
        statements.append(Capability("images", "degraded", "skip_images is set, so Markdown body images are not rendered"))
    artifacts = [context.output_artifact(DOCX_MEDIA_TYPE)]
    provenance: dict[str, Any] = {"renderer": "md2docx-template" if config.template is not None else "md2docx-standalone"}
    if config.template is None:
        with contextlib.redirect_stdout(sys.stderr):
            run_md2docx(namespace, echo=False)
    else:
        with tempfile.TemporaryDirectory(prefix="docforge-compile-") as scratch:
            namespace.sidecar_dir = Path(scratch)
            if context.citation_base is not None:
                namespace.citation_base = context.citation_base
            with contextlib.redirect_stdout(sys.stderr):
                run_md2docx(namespace, echo=False)
            sidecar = Path(scratch) / context.output.with_suffix(".manifest.json").name
            assembly = json.loads(sidecar.read_text(encoding="utf-8"))
        provenance["assembly_verification"] = assembly["verification"]
        if context.citations_output is not None:
            record = _citations_record(context.target, assembly, namespace.citation_base)
            context.citations_output.write_text(
                json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8",
            )
            artifacts.append(context.citations_artifact())
    return BackendResult(tuple(artifacts), CapabilityReport(context.backend, tuple(statements)), provenance=provenance)


def build_tex_docx(context: BuildContext) -> BackendResult:
    """Render the LaTeX source with ``run_tex2docx``."""

    from ..adapters.legacy import run_tex2docx

    config: TexDocxConfig = context.config
    namespace = config.to_namespace(str(context.source.main), context.output, root=context.workspace)
    if context.projection is not None:
        namespace._figure_sizes = context.projection.figure_sizes(context.workspace)
    # The TeX converter prints a progress line; keep standard output free
    # for the caller (``docforge compile`` prints JSON there).
    with contextlib.redirect_stdout(sys.stderr):
        run_tex2docx(namespace, echo=False)
    return BackendResult(
        (context.output_artifact(DOCX_MEDIA_TYPE),),
        CapabilityReport(context.backend, (Capability("render.docx", "supported"),)),
        provenance={"renderer": "tex2docx"},
    )


MARKDOWN_DOCX = Backend(
    name="markdown-docx",
    source_formats=("markdown",),
    output_format="docx",
    config_schema=MarkdownDocxConfig,
    build=build_markdown_docx,
    check=_check_markdown_docx,
    citations=_writes_citations,
    limitations=(_NO_LOSS_REPORT,),
)

TEX_DOCX = Backend(
    name="tex-docx",
    source_formats=("latex",),
    output_format="docx",
    config_schema=TexDocxConfig,
    build=build_tex_docx,
    limitations=(
        _NO_LOSS_REPORT,
        "citation numbers are computed inside one render; no citation map is handed to or from another target",
    ),
)


__all__ = ["CITATIONS_SCHEMA", "DOCX_MEDIA_TYPE", "MARKDOWN_DOCX", "TEX_DOCX", "build_markdown_docx", "build_tex_docx"]
