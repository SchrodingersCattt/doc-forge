"""Public conversion API.

``read``, ``write``, ``convert``, ``restyle``, and ``audit`` are the stable
entry points. Existing ``md2docx`` and ``tex2docx`` commands call the same
legacy builders, so those outputs stay on the historical renderer.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from .adapters.protocol import (
    AuditFailedError,
    ConversionError,
    LossReport,
    ReadOptions,
    ReadResult,
    WriteOptions,
    WriteResult,
    default_loss_policy,
    ensure_publishable,
    finding,
    is_loss,
    require_valid_document,
)
from .pipeline.models import Diagnostic, ValidationReport
from .semantic import SemanticDocument


def read(source: Path | str, *, fidelity: str = "semantic", loss_policy: str | None = None) -> ReadResult:
    """Read a Markdown, LaTeX, or DOCX file into a SemanticDocument."""

    path = Path(source)
    if fidelity not in {"semantic", "preserve"}:
        raise ConversionError("fidelity must be semantic or preserve", code="FIDELITY")
    policy = default_loss_policy(fidelity, loss_policy)  # type: ignore[arg-type]
    fmt = sniff_source(path)
    reader = _readers()[fmt]
    result = reader.read(path, options=ReadOptions(fidelity=fidelity, loss_policy=policy))  # type: ignore[arg-type]
    diagnostics = _escalate(result.diagnostics, fidelity)
    return replace(result, diagnostics=diagnostics, origin=path.resolve())


def write(
    loaded: ReadResult | SemanticDocument,
    output: Path | str,
    *,
    fidelity: str = "semantic",
    loss_policy: str | None = None,
    force: bool = False,
    style: object | None = None,
) -> WriteResult:
    """Write a document.

    An unchanged DOCX is copied only after its on-disk SHA-256 still matches
    the snapshot from ``read``. A preserve-mode edit of that DOCX is a
    ``SOURCE_PATCH`` when the change is a supported paragraph edit, and is
    refused otherwise. It is not rebuilt. Unchanged Markdown or TeX is
    rebuilt by the legacy renderer.
    """

    destination = Path(output)
    if fidelity not in {"semantic", "preserve"}:
        raise ConversionError("fidelity must be semantic or preserve", code="FIDELITY")
    policy = default_loss_policy(fidelity, loss_policy)  # type: ignore[arg-type]
    if isinstance(loaded, ReadResult):
        if loaded.origin_format == "docx" and fidelity == "preserve":
            _require_fresh_source(loaded)
            if loaded.unchanged():
                return convert(
                    loaded.origin, destination, fidelity=fidelity, loss_policy=policy, force=force, style=style,
                )
            return _patch_preserved_docx(
                loaded, destination, fidelity=fidelity, loss_policy=policy, force=force, style=style,
            )
        if loaded.origin is not None and loaded.unchanged():
            _require_fresh_source(loaded)
            return convert(
                loaded.origin, destination, fidelity=fidelity, loss_policy=policy, force=force, style=style,
            )
        document = loaded.document
        origin = loaded.origin
        diagnostics = loaded.diagnostics
    else:
        document = loaded
        origin = None
        diagnostics = ()
    return _write_semantic(
        document, destination, fidelity=fidelity, loss_policy=policy, force=force, style=style,
        diagnostics=diagnostics, origin=origin,
    )


def convert(
    source: Path | str,
    output: Path | str,
    *,
    fidelity: str = "semantic",
    loss_policy: str | None = None,
    style: object | None = None,
    force: bool = False,
    title: str | None = None,
    si: Path | str | None = None,
    bib: Path | str | None = None,
    target: str = "main",
) -> WriteResult:
    """Convert between Markdown, LaTeX, and DOCX.

    The loss policy is checked first: the read diagnostics, plus the
    renderer's citation findings for a Markdown or LaTeX source rendered to
    DOCX, must pass ``loss_policy`` before anything is rendered or staged. A
    refusal raises ``ConversionError`` with code ``LOSS_POLICY`` and leaves
    ``output`` untouched.

    A DOCX output is built at a staging path beside ``output`` and
    :func:`audit` runs on the staged file. A ``fail`` status raises
    :class:`~docforge.adapters.protocol.AuditFailedError` (a
    ``ConversionError`` with code ``AUDIT_FAILED`` and a
    :class:`docforge.publish.VerificationError`) whose ``report`` is the
    failing ``ValidationReport``; nothing is published and an existing
    ``output`` is left byte-identical. ``pass``, ``warn``, and
    ``unavailable`` are published, and ``WriteResult.validation`` is that
    report. Markdown and LaTeX outputs built from a semantic document are
    audited the same way before they are written.

    A DOCX to Markdown or LaTeX export is checked after it is written (the
    file exists and decodes as UTF-8; a blank file is a warning). A failed
    check is returned in ``result.validation``, not raised. The
    ``docforge convert`` command exits 1 on a failed audit or a failed
    returned check and prints the diagnostics to stderr.
    """

    src = Path(source)
    dest = Path(output)
    if fidelity not in {"semantic", "preserve"}:
        raise ConversionError("fidelity must be semantic or preserve", code="FIDELITY")
    policy = default_loss_policy(fidelity, loss_policy)  # type: ignore[arg-type]
    source_format = sniff_source(src)
    target_format = sniff_target(dest)
    if source_format == "docx" and target_format != "docx" and fidelity == "preserve":
        raise ConversionError(
            "preserve fidelity does not rebuild DOCX as another format",
            code="LOSS_POLICY",
            diagnostics=(finding("error", "fidelity.preserve", "cross-format output would drop native DOCX constructs"),),
        )
    if source_format == target_format == "docx" and style is None:
        from .roundtrip import SourceSnapshot, ensure_distinct_paths, exact_reuse

        ensure_distinct_paths(dest, source=src)
        snapshot = SourceSnapshot.from_file(src)
        validation = _publish_audited(
            lambda staged: exact_reuse(src, staged, snapshot=snapshot, force=True), dest, force=force,
        )
        return WriteResult(dest, "EXACT_REUSE", LossReport(policy), validation)
    if source_format == target_format == "docx" and style is not None:
        return restyle(src, dest, profile=style, loss_policy=policy, force=force)
    if {source_format, target_format} == {"markdown", "latex"} or (
        target_format in {"markdown", "latex"} and source_format in {"markdown", "latex"}
    ):
        loaded = read(src, fidelity=fidelity, loss_policy=policy)
        ensure_publishable(LossReport(policy, loaded.diagnostics))
        return _write_semantic(
            loaded.document, dest, fidelity=fidelity, loss_policy=policy, force=force,
            diagnostics=loaded.diagnostics, origin=src,
        )
    if target_format == "docx" and source_format in {"markdown", "latex"}:
        return _legacy_docx(
            src, dest, source_format=source_format, policy=policy, force=force, style=style,
            title=title, si=Path(si) if si else None, bib=Path(bib) if bib else None, target=target,
        )
    if source_format == "docx" and target_format in {"markdown", "latex"}:
        loaded = read(src, fidelity="semantic", loss_policy=policy)
        ensure_publishable(LossReport(policy, loaded.diagnostics))
        if target_format == "markdown":
            from .markdown import docx_to_markdown

            docx_to_markdown(src, output=dest, force=force)
            message = "DOCX to Markdown is a semantic export"
        else:
            from .tex import docx_to_tex

            docx_to_tex(src, output=dest, force=force)
            message = "DOCX to LaTeX is a semantic export"
        notice = finding("warning", "docx.semantic_export", message)
        return WriteResult(dest, "REBUILD", LossReport(policy, loaded.diagnostics + (notice,)), _check_text_export(dest))
    raise ConversionError(f"unsupported conversion: {source_format} -> {target_format}", code="UNSUPPORTED_CONVERSION")


def restyle(
    source: Path | str,
    output: Path | str,
    *,
    profile: object,
    preserve_content: bool = True,
    loss_policy: str | None = None,
    force: bool = False,
    drop_historical_defaults: bool = False,
) -> WriteResult:
    """Restyle a DOCX from a StyleProfile without rewriting its text.

    The restyled DOCX is staged and audited before it is published, as in
    :func:`convert`: a failed audit raises ``AuditFailedError`` and leaves
    ``output`` untouched.
    """

    from .style.engine import restyle_docx

    policy = default_loss_policy("preserve", loss_policy)  # type: ignore[arg-type]
    src, dest = Path(source), Path(output)
    if src.resolve() == dest.resolve():
        raise ConversionError("restyle output must be a different file", code="PATH_COLLISION")
    summary: dict = {}

    def build(staged: Path) -> None:
        summary.update(restyle_docx(
            src, staged, profile, force=True, preserve_content=preserve_content,  # type: ignore[arg-type]
            drop_historical_defaults=drop_historical_defaults,
        ))

    validation = _publish_audited(build, dest, force=force)
    diagnostics = [
        finding("info", "style.applied", "style role applied to matching paragraphs", role=str(role))
        for role in summary.get("roles") or []
    ]
    diagnostics.extend(
        finding("info", "style.unused", "style role matched no paragraphs", role=str(role))
        for role in summary.get("unused") or []
    )
    if summary.get("template"):
        diagnostics.append(finding(
            "info", "style.template", "style definitions imported from the profile template",
            template=Path(str(summary["template"])).name,
        ))
    if summary.get("page"):
        diagnostics.append(finding("info", "style.page", "page setup applied"))
    if not diagnostics:
        diagnostics.append(finding("info", "style.unused", "style profile matched no paragraphs"))
    report = LossReport(policy, tuple(diagnostics))
    return WriteResult(dest, str(summary["execution_mode"]), report, validation, None)  # type: ignore[arg-type]


def audit(path: Path | str) -> ValidationReport:
    """Audit a DOCX package. Non-DOCX paths are reported as unavailable."""

    target = Path(path)
    if target.suffix.casefold() not in {".docx", ".docm", ".dotx", ".dotm"}:
        return ValidationReport("unavailable", (finding("info", "audit.skipped", "audit currently checks DOCX packages"),))
    from .adapters.docx import audit_docx

    return audit_docx(target)


def _publish_audited(build: Callable[[Path], object], dest: Path, *, force: bool) -> ValidationReport:
    """Build at a staging path beside *dest*, audit it, and publish unless it fails.

    ``build`` writes the candidate to the path it is given. A ``fail`` audit
    raises :class:`AuditFailedError` and leaves *dest* as it was. ``pass``,
    ``warn``, and ``unavailable`` are published and the report is returned.
    """

    from .publish import publish_file, staged_output

    dest = Path(dest)
    if dest.is_dir():
        raise IsADirectoryError(f"Output is a directory: {dest}")
    if not force and (dest.exists() or dest.is_symlink()):
        raise FileExistsError(f"Output exists; pass --force to overwrite: {dest}")
    reports: list[ValidationReport] = []

    def gate(staged: Path) -> None:
        report = audit(staged)
        if report.status == "fail":
            raise AuditFailedError("output audit failed; nothing was published", report)
        reports.append(report)

    with staged_output(dest) as staged:
        build(staged)
        publish_file(staged, dest, verify=gate, overwrite=force)
    return reports[0]


def _check_text_export(path: Path) -> ValidationReport:
    """Check a Markdown or LaTeX export: present, UTF-8, and not blank.

    A missing or undecodable file fails. A blank file is a warning, because a
    DOCX with no body text legitimately exports to nothing.
    """

    try:
        payload = Path(path).read_bytes()
    except OSError:
        return ValidationReport("fail", (finding("error", "export.missing", "export was not written"),))
    try:
        payload.decode("utf-8")
    except UnicodeDecodeError:
        return ValidationReport("fail", (finding("error", "export.encoding", "export is not valid UTF-8"),))
    metrics = {"export": "text", "size_bytes": len(payload)}
    if not payload.strip():
        return ValidationReport("warn", (finding("warning", "export.empty", "export is empty"),), metrics)
    return ValidationReport("pass", metrics=metrics)


def sniff_source(path: Path) -> str:
    path = Path(path)
    suffix = path.suffix.casefold()
    if suffix in {".md", ".markdown"}:
        if not path.is_file():
            raise FileNotFoundError(path)
        return "markdown"
    if suffix in {".tex", ".latex"}:
        if not path.is_file():
            raise FileNotFoundError(path)
        return "latex"
    if suffix in {".docx", ".docm", ".dotx", ".dotm"}:
        from .output import detect_format

        detect_format(path)
        return "docx"
    raise ConversionError("unsupported source format", code="UNSUPPORTED_FORMAT")


def sniff_target(path: Path) -> str:
    suffix = Path(path).suffix.casefold()
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix in {".tex", ".latex"}:
        return "latex"
    if suffix == ".docx":
        return "docx"
    raise ConversionError("unsupported target format", code="UNSUPPORTED_FORMAT")


def _readers() -> Mapping[str, object]:
    from .adapters.docx import DocxReader
    from .adapters.latex import LatexReader
    from .adapters.markdown import MarkdownReader

    return {"markdown": MarkdownReader(), "latex": LatexReader(), "docx": DocxReader()}


def _patch_preserved_docx(loaded: ReadResult, output: Path, *, fidelity: str, loss_policy: str | None, force: bool, style) -> WriteResult:
    """Patch a DOCX in place. Never fall through to a semantic rebuild."""

    from .adapters.patch import patch_docx

    if loaded.origin is None:
        raise ConversionError("preserve fidelity needs the source snapshot", code="STALE_SOURCE")
    policy = default_loss_policy(fidelity, loss_policy)  # type: ignore[arg-type]
    if style is None:
        if Path(loaded.origin).resolve() == Path(output).resolve():
            raise ConversionError("patch output must be a different file", code="PATH_COLLISION")
        summary: dict[str, int | str] = {}

        def build(staged: Path) -> None:
            summary.update(patch_docx(loaded.origin, staged, loaded.document, force=True))  # type: ignore[arg-type]

        validation = _publish_audited(build, output, force=force)
        return WriteResult(output, "SOURCE_PATCH", LossReport(policy, _patch_findings(summary)), validation, None)
    import tempfile

    with tempfile.TemporaryDirectory(prefix="docforge-patch-") as directory:
        staged = Path(directory) / "patched.docx"
        summary = patch_docx(loaded.origin, staged, loaded.document, force=True)
        result = restyle(staged, output, profile=style, loss_policy=policy, force=force)
    extra = _patch_findings(summary)
    report = LossReport(policy, extra + result.loss_report.diagnostics)
    return WriteResult(result.output, "SOURCE_PATCH", report, result.validation, result.manifest)


def _patch_findings(summary: dict[str, int | str]) -> tuple[Diagnostic, ...]:
    findings = []
    for name in ("replaced", "inserted", "deleted"):
        count = int(summary.get(name) or 0)
        if count:
            findings.append(finding("info", f"patch.{name}", f"{count} paragraph(s) {name}", count=count))
    return tuple(findings)


def _legacy_docx(source: Path, output: Path, *, source_format: str, policy: str, force: bool, style, title, si, bib, target: str) -> WriteResult:
    from .adapters.legacy import (
        md2docx_citation_findings,
        md2docx_namespace,
        run_md2docx,
        run_tex2docx,
        tex2docx_citation_findings,
        tex2docx_namespace,
        tex2docx_rendered_source,
    )

    # Read the file the renderer writes: for target="si" that is the SI file.
    rendered = source if source_format == "markdown" else tex2docx_rendered_source(source, si, target)
    loaded = read(rendered, fidelity="semantic", loss_policy=policy)
    # The legacy renderer, not the reader, decides which citations resolve.
    if source_format == "markdown":
        renderer_findings = md2docx_citation_findings(loaded.document)
    else:
        renderer_findings = tex2docx_citation_findings(loaded.document, bib)
    diagnostics = loaded.diagnostics + renderer_findings
    ensure_publishable(LossReport(policy, diagnostics))
    if style is None:
        def build(staged: Path) -> None:
            if source_format == "markdown":
                run_md2docx(md2docx_namespace(source, staged, force=True, title=title), echo=False)
            else:
                run_tex2docx(tex2docx_namespace(source, staged, si=si, bib=bib, target=target, force=True), echo=False)

        validation = _publish_audited(build, output, force=force)
        return WriteResult(output, "REBUILD", LossReport(policy, diagnostics), validation)
    import tempfile

    with tempfile.TemporaryDirectory(prefix="docforge-style-") as directory:
        staged = Path(directory) / "staged.docx"
        if source_format == "markdown":
            run_md2docx(md2docx_namespace(source, staged, force=True, title=title), echo=False)
        else:
            run_tex2docx(tex2docx_namespace(source, staged, si=si, bib=bib, target=target, force=True), echo=False)
        result = restyle(
            staged, output, profile=style, loss_policy=policy, force=force, drop_historical_defaults=True,
        )
    # The DOCX was rebuilt from Markdown or LaTeX; restyling it afterwards
    # does not make the conversion a source patch. The loss report keeps the
    # read and renderer findings ahead of the style findings.
    return replace(
        result,
        execution_mode="REBUILD",
        loss_report=LossReport(policy, diagnostics + result.loss_report.diagnostics),
    )


def _write_semantic(
    document: SemanticDocument,
    output: Path,
    *,
    fidelity: str,
    loss_policy: str | None,
    force: bool,
    style=None,
    diagnostics: tuple[Diagnostic, ...] = (),
    origin: Path | None = None,
) -> WriteResult:
    from .adapters.latex import LatexWriter
    from .adapters.markdown import MarkdownWriter

    policy = default_loss_policy(fidelity, loss_policy)  # type: ignore[arg-type]
    target = sniff_target(output)
    options = WriteOptions(fidelity=fidelity, loss_policy=policy, force=force, style=style)  # type: ignore[arg-type]
    require_valid_document(document)
    if target == "latex":
        plan = LatexWriter().plan(document, source=None, options=options)
    elif target in {"markdown", "docx"}:
        plan = MarkdownWriter().plan(document, source=None, options=options)
    else:
        raise ConversionError("unsupported target format", code="UNSUPPORTED_FORMAT")
    plan = replace(plan, origin=origin)
    if target == "docx":
        from .adapters.legacy import md2docx_citation_findings

        diagnostics = diagnostics + md2docx_citation_findings(document)
    report = LossReport(policy, diagnostics + plan.loss_report.diagnostics, plan.loss_report.dropped)
    ensure_publishable(report)
    if target == "docx":
        import tempfile

        from .adapters.legacy import md2docx_namespace, run_md2docx
        from .adapters.markdown import render_markdown

        with tempfile.TemporaryDirectory(prefix="docforge-semantic-") as directory:
            staged = Path(directory) / "document.md"
            staged.write_text(render_markdown(document), encoding="utf-8")
            if style is None:
                validation = _publish_audited(
                    lambda candidate: run_md2docx(md2docx_namespace(staged, candidate, force=True), echo=False),
                    output, force=force,
                )
                return WriteResult(output, "REBUILD", report, validation)
            interim = Path(directory) / "interim.docx"
            run_md2docx(md2docx_namespace(staged, interim, force=True), echo=False)
            result = restyle(
                interim, output, profile=style, loss_policy=policy, force=force, drop_historical_defaults=True,
            )
        return replace(
            result,
            execution_mode="REBUILD",
            loss_report=LossReport(policy, report.diagnostics + result.loss_report.diagnostics, report.dropped),
        )
    writer = MarkdownWriter() if target == "markdown" else LatexWriter()
    result = writer.write(replace_plan_report(plan, report), output)
    return WriteResult(result.output, "REBUILD", report, result.validation)


def replace_plan_report(plan, report: LossReport):
    from dataclasses import replace as replace_dataclass

    return replace_dataclass(plan, loss_report=report)


def _require_fresh_source(loaded: ReadResult) -> None:
    if loaded.origin is None or loaded.source is None:
        raise ConversionError("reuse needs the source snapshot", code="STALE_SOURCE")
    digest = hashlib.sha256(Path(loaded.origin).read_bytes()).hexdigest()
    if digest != loaded.source.sha256:
        raise ConversionError("source file changed after it was read", code="STALE_SOURCE")


def _escalate(diagnostics: tuple[Diagnostic, ...], fidelity: str) -> tuple[Diagnostic, ...]:
    if fidelity != "preserve":
        return diagnostics
    escalated = []
    for item in diagnostics:
        if item.severity == "warning" and is_loss(item):
            escalated.append(Diagnostic("error", item.code, item.message, details=dict(item.details)))
        else:
            escalated.append(item)
    return tuple(escalated)


__all__ = ["audit", "convert", "read", "restyle", "sniff_source", "sniff_target", "write"]
